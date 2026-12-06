"""
    .. module:: lvdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LvDestroyStages — reverses apply for the libvirt venue
               provisioner: destroys + undefines domains, deletes cloned
               volumes, undefines networks, and cleans up VPN devices.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging

from typing import Any, Dict, List, Optional, Set

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import (
    delete_vpn_device, deregister_devices_by_hostname
)

from ccai.provisioning.venues.libvirt.libvirtspec import LibvirtSpec
from ccai.provisioning.venues.libvirt.libvirtvenueconfig import (
    LibvirtVenueConfig
)
from ccai.provisioning.venues.libvirt.lvapplystages import (
    render_join_hostname
)
from ccai.provisioning.venues.libvirt.lvmetadatatranslator import (
    LvMetadataTranslator
)
from ccai.provisioning.venues.libvirt.lvnaming import (
    boot_volume_name_for, resource_name_for, run_suffix,
    seed_volume_name_for, spec_name_from
)


logger = logging.getLogger(__name__)


class LvDestroyStages:
    """
        The libvirt destroy stages.

        Destroy reverses apply: each run-owned domain is destroyed (force
        power-off) then undefined; the domain's cloned boot volume and
        cloud-init seed volume are deleted; each run-owned network is
        stopped and undefined; and VPN devices of VPN-joined domains are
        de-registered by their join hostname.

        A domain is the run's only when its embedded ``codecraftai-run-id``
        metadata equals the run id; a name match alone never deletes a
        domain (MYT-086).  Networks and data volumes carry no metadata: with
        a spec they are matched by their exact names; without one, by the
        run-token suffix (a hash of the FULL run id).  Every step is
        attempted and failures are raised together at the end (D42 P3).
    """

    def __init__(self, *, client: Any,
                 config: LibvirtVenueConfig) -> None:
        """
            Construct an LvDestroyStages.

            :param client: The libvirt interop client.
            :param config: The :class:`LibvirtVenueConfig`.
        """
        self._client = client
        self._config = config
        self._metadata_translator = LvMetadataTranslator()
        self._legacy_names: bool = False
        return

    def set_legacy_names(self, *, legacy: bool) -> None:
        """
            Select the pre-1.4 venue-side names for the current operation.

            :param legacy: Whether the run uses legacy names (D42 P1).
        """
        self._legacy_names = legacy
        return

    def destroy(self, *, spec: Optional[LibvirtSpec], run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Tear down every run-owned resource in reverse order.

            :param spec: The :class:`LibvirtSpec`, or ``None`` when
                destroying from a persisted run id.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.

            :raises: ProvisioningDestroyError after the sweep when any
                step failed.
        """
        sweep = DestroySweep(venue_name="libvirt")
        domain_names = sweep.run(
            step="list owned domains",
            func=lambda: self.owned_domain_names(run_id=run_id,
                                                 aspects=aspects)) or []
        for name in domain_names:
            sweep.run(step="domain {}".format(name),
                      func=lambda name=name: self._remove_domain(
                          name=name, aspects=aspects))
        sweep.run(step="volumes", func=lambda: self._destroy_volumes(
            spec=spec, run_id=run_id, domain_names=domain_names,
            sweep=sweep, aspects=aspects))
        sweep.run(step="networks", func=lambda: self._destroy_networks(
            spec=spec, run_id=run_id, sweep=sweep, aspects=aspects))
        self._cleanup_vpn_devices(spec=spec, run_id=run_id,
                                  vpn_records=vpn_records,
                                  vpn_control_plane=vpn_control_plane,
                                  aspects=aspects)
        sweep.raise_if_failed()
        return

    def owned_domain_names(self, *, run_id: str, aspects: Any) -> List[str]:
        """
            List the venue-side names of the domains this run owns, decided
            by the embedded run-id metadata.

            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.

            :returns: The owned domain names.
        """
        names: List[str] = []
        for domain in self._client.domains.list_domains(aspects=aspects):
            domain_xml = self._client.domains.get_domain_xml(
                name=domain.name, aspects=aspects)
            embedded = self._metadata_translator.extract_run_id(
                domain_xml=domain_xml)
            if embedded == run_id:
                names.append(domain.name)
        rtnval = names
        return rtnval

    def _remove_domain(self, *, name: str, aspects: Any) -> None:
        """
            Force power-off then undefine one domain.

            :param name: The venue-side domain name.
            :param aspects: Behaviour control for the interop client.
        """
        self._client.domains.destroy_domain(name=name, aspects=aspects)
        self._client.domains.undefine_domain(name=name, aspects=aspects)
        return

    def _destroy_volumes(self, *, spec: Optional[LibvirtSpec], run_id: str,
                         domain_names: List[str], sweep: DestroySweep,
                         aspects: Any) -> None:
        """
            Delete the run's boot, seed and data volumes.

            :param spec: The :class:`LibvirtSpec` or ``None``.
            :param run_id: The provisioning run id.
            :param domain_names: The owned domain names (metadata-verified).
            :param sweep: The destroy sweep collecting failures.
            :param aspects: Behaviour control for the interop client.
        """
        legacy = self._legacy_names
        boot_pool = self._config.boot_disk_pool
        seed_pool = self._config.cloudinit_pool

        wanted: Set[Any] = set()
        for name in domain_names:
            wanted.add((boot_pool, "{}-boot.qcow2".format(name)))
            wanted.add((seed_pool, "{}-seed.iso".format(name)))
        if spec is not None:
            for instance in spec.instances:
                wanted.add((boot_pool, boot_volume_name_for(
                    instance_spec_name=instance.name, run_id=run_id,
                    legacy=legacy)))
                wanted.add((seed_pool, seed_volume_name_for(
                    instance_spec_name=instance.name, run_id=run_id,
                    legacy=legacy)))
            for volume in spec.volumes:
                wanted.add((boot_pool, resource_name_for(
                    spec_name=volume.name, run_id=run_id, legacy=legacy)))
        elif legacy is False:
            suffix = run_suffix(run_id=run_id)
            live = self._client.volumes.list_volumes(pool_name=boot_pool,
                                                     aspects=aspects)
            for volume in live:
                if volume.name.endswith(suffix):
                    wanted.add((boot_pool, volume.name))
        else:
            logger.warning("libvirt destroy without a spec cannot identify "
                           "the legacy-named data volumes of run %s; they "
                           "are left in place.", run_id)

        for pool_name, name in sorted(wanted):
            sweep.run(step="volume {}/{}".format(pool_name, name),
                      func=lambda pool_name=pool_name, name=name:
                          self._client.volumes.delete_volume(
                              pool_name=pool_name, name=name,
                              aspects=aspects))
        return

    def _destroy_networks(self, *, spec: Optional[LibvirtSpec], run_id: str,
                          sweep: DestroySweep, aspects: Any) -> None:
        """
            Stop then undefine every run-owned network.

            :param spec: The :class:`LibvirtSpec` or ``None``.
            :param run_id: The provisioning run id.
            :param sweep: The destroy sweep collecting failures.
            :param aspects: Behaviour control for the interop client.
        """
        legacy = self._legacy_names
        owned_names: Optional[Set[str]] = None
        if spec is not None:
            owned_names = set(
                resource_name_for(spec_name=network.name, run_id=run_id,
                                  legacy=legacy)
                for network in spec.networks)
        elif legacy is True:
            logger.warning("libvirt destroy without a spec cannot identify "
                           "the legacy-named networks of run %s; they are "
                           "left in place.", run_id)
            return

        live = self._client.networks.list_networks(aspects=aspects)
        for network in live:
            if owned_names is not None:
                owned = network.name in owned_names
            else:
                owned = spec_name_from(venue_name=network.name,
                                       run_id=run_id) is not None
            if not owned:
                continue
            sweep.run(step="network {}".format(network.name),
                      func=lambda name=network.name: self._remove_network(
                          name=name, aspects=aspects))
        return

    def _remove_network(self, *, name: str, aspects: Any) -> None:
        """
            Stop then undefine one network.

            :param name: The venue-side network name.
            :param aspects: Behaviour control for the interop client.
        """
        self._client.networks.stop_network(name=name, aspects=aspects)
        self._client.networks.undefine_network(name=name, aspects=aspects)
        return

    def _cleanup_vpn_devices(self, *, spec: Optional[LibvirtSpec],
                             run_id: str,
                             vpn_records: List[Dict[str, Any]],
                             vpn_control_plane: Optional[Any],
                             aspects: Any) -> None:
        """
            De-register the VPN devices of VPN-joined domains: by the join
            hostnames recomputed from the spec (MYT-595), plus any device id
            the integration layer recorded.

            :param spec: The :class:`LibvirtSpec` or ``None``.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        if vpn_control_plane is None:
            return
        if spec is not None:
            hostnames = [
                render_join_hostname(instance=instance, index=index,
                                     run_id=run_id)
                for index, instance in enumerate(spec.instances)
                if instance.vpn_join is not None]
            deregister_devices_by_hostname(
                vpn_control_plane=vpn_control_plane, hostnames=hostnames,
                aspects=aspects)
        for record in vpn_records:
            device_id = record.get("vpn_device_id", None)
            if device_id is None or len(str(device_id)) == 0:
                continue
            delete_vpn_device(vpn_control_plane=vpn_control_plane,
                              device_id=device_id, aspects=aspects)
        return
