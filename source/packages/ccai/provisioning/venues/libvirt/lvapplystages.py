"""
    .. module:: lvapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LvApplyStages — the network / pool / volume / domain apply
               stages for the libvirt venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import ipaddress
import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.cloudinit.nocloudisobuilder import build_nocloud_iso
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.vpn.hostnametemplate import render_hostname
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.libvirt.libvirtspec import LibvirtSpec
from ccai.provisioning.venues.libvirt.libvirtvenueconfig import (
    LibvirtVenueConfig
)
from ccai.provisioning.venues.libvirt.lvdomainxmlbuilder import (
    LvDomainXmlBuilder
)
from ccai.provisioning.venues.libvirt.lverrors import LvValidationError
from ccai.provisioning.venues.libvirt.lvmetadatatranslator import (
    LvMetadataTranslator
)
from ccai.provisioning.venues.libvirt.lvnaming import (
    boot_volume_name_for, resource_name_for, seed_volume_name_for
)
from ccai.provisioning.venues.libvirt.lvseedisobuilder import (
    LvSeedIsoBuilder
)
from ccai.provisioning.venues.runscope import raise_foreign_resource_conflict

from ccai.provisioning.venuedrivers import require_venue_driver

require_venue_driver(venue="libvirt", driver_module="ccai.interop.libvirt",
                     driver_distribution="codecraftai-interop-libvirt")

from ccai.interop.libvirt.specs.libvirtnetworkspec import (
    LibvirtNetworkSpec
)
from ccai.interop.libvirt.specs.libvirtvolumespec import LibvirtVolumeSpec


# Gibibyte conversion factor for neutral GB volume sizing.
_GIB = 1024 * 1024 * 1024


def client_can_upload_volumes(*, client: Any) -> bool:
    """
        Whether the libvirt client can upload bytes into a volume.

        The seed ISO is built locally and uploaded into its pool volume
        with ``volumes.upload_volume(*, pool_name, name, content, aspects)``
        (``virsh vol-upload``, MYT-084).  codecraftai-interop-libvirt 1.4.0
        and later offer it; validate refuses a client without it for an
        instance that needs a seed.

        :param client: The libvirt interop client.

        :returns: True when ``client.volumes.upload_volume`` is callable.
    """
    upload = getattr(getattr(client, "volumes", None), "upload_volume", None)
    rtnval = upload is not None and callable(upload)
    return rtnval


def instance_needs_seed(*, instance: CloudInstance, keypairs: List[Any]) -> bool:
    """
        Whether an instance cannot be bootstrapped without a NoCloud seed.

        :param instance: The neutral :class:`CloudInstance`.
        :param keypairs: The spec's keypairs (their keys are injected
            through the seed).

        :returns: True when the instance declares bootstrap content
            (keys, a VPN join, Python environments or a user-data script).
    """
    rtnval = (len(keypairs) > 0
              or instance.vpn_join is not None
              or instance.user_data_script is not None
              or bool(instance.python_environments))
    return rtnval


def render_join_hostname(*, instance: CloudInstance, index: int,
                         run_id: str) -> str:
    """
        Render an instance's VPN join hostname from its
        ``vpn_join.hostname_template`` (MYT-418).

        Documented template tokens: ``{name}`` (the instance name),
        ``{instance_name}`` (alias of ``{name}``), ``{index}`` (the
        instance's position in the spec) and ``{run_id}``.  Used at apply
        (cloud-init) and at destroy (VPN de-registration by hostname).

        :param instance: The neutral :class:`CloudInstance` (with vpn_join).
        :param index: The instance's position in ``spec.instances``.
        :param run_id: The provisioning run id.

        :returns: The rendered, DNS-normalised hostname.
    """
    context: Dict[str, Any] = {"name": instance.name,
                               "instance_name": instance.name,
                               "index": index, "run_id": run_id}
    rtnval = render_hostname(template=instance.vpn_join.hostname_template,
                             context=context)
    return rtnval


def network_spec_for(*, venue_name: str, cidr: str) -> LibvirtNetworkSpec:
    """
        Build the NAT network spec of a neutral network (MYT-594).

        The network's CIDR becomes the libvirt ``<ip>`` (first host as the
        gateway) and a ``<dhcp>`` range over the remaining hosts.

        :param venue_name: The venue-side network name.
        :param cidr: The neutral network CIDR (IPv4).

        :returns: A :class:`LibvirtNetworkSpec`.

        :raises: LvValidationError for a CIDR libvirt cannot address.
    """
    try:
        network = ipaddress.ip_network(cidr, strict=False)
    except ValueError as xcpt:
        err_msg = "libvirt network CIDR {!r} is not valid: {}".format(cidr, xcpt)
        raise LvValidationError(err_msg) from xcpt
    if network.version != 4 or network.num_addresses < 4:
        err_msg_lines = ["libvirt NAT networks need an IPv4 CIDR with room "
                         "for a gateway and a DHCP range (/30 or larger)."]
        err_msg_lines.append("CIDR: {}".format(cidr))
        err_msg = os.linesep.join(err_msg_lines)
        raise LvValidationError(err_msg)
    gateway = network.network_address + 1
    rtnval = LibvirtNetworkSpec(
        name=venue_name, forward_mode="nat", ip_address=str(gateway),
        netmask=str(network.netmask), dhcp_start=str(gateway + 1),
        dhcp_end=str(network.broadcast_address - 1))
    return rtnval


class LvApplyResult:
    """
        Accumulator carrying the created / skipped resources produced by
        the libvirt apply stages plus the VPN-device records the destroy
        stage must clean up.
    """

    def __init__(self) -> None:
        """
            Construct an empty LvApplyResult.
        """
        self.created: List[ProvisionedResource] = []
        self.updated: List[ProvisionedResource] = []
        self.skipped: List[str] = []
        self.vpn_records: List[Dict[str, Any]] = []
        return


class LvApplyStages:
    """
        The libvirt apply stages.

        Apply runs in dependency order: Networks define+start → Storage
        Pools define+start → base-image boot-volume clones (qcow2
        backing chain) → cloud-init seed-ISO build+upload → Domain
        define+start.  Every stage is idempotent — a resource whose
        venue-side name already exists is a SKIP and no mutating call is
        issued for it.
    """

    def __init__(self, *, client: Any, config: LibvirtVenueConfig,
                 domain_builder: Optional[LvDomainXmlBuilder] = None,
                 seed_builder: Optional[LvSeedIsoBuilder] = None) -> None:
        """
            Construct an LvApplyStages.

            :param client: The libvirt interop client.
            :param config: The :class:`LibvirtVenueConfig`.
            :param domain_builder: Optional :class:`LvDomainXmlBuilder`;
                defaults to a fresh instance.
            :param seed_builder: Optional :class:`LvSeedIsoBuilder`;
                defaults to a fresh instance.
        """
        self._client = client
        self._config = config
        if domain_builder is not None:
            self._domain_builder: LvDomainXmlBuilder = domain_builder
        else:
            self._domain_builder = LvDomainXmlBuilder()
        if seed_builder is not None:
            self._seed_builder: LvSeedIsoBuilder = seed_builder
        else:
            self._seed_builder = LvSeedIsoBuilder()
        self._metadata_translator = LvMetadataTranslator()
        self._legacy_names: bool = False
        return

    def set_legacy_names(self, *, legacy: bool) -> None:
        """
            Select the pre-1.4 venue-side names for the current operation
            (a run whose resources predate the rename, D42 P1).

            :param legacy: Whether the run uses legacy names.
        """
        self._legacy_names = legacy
        return

    def check_base_images(self, *, spec: LibvirtSpec, aspects: Any) -> None:
        """
            Verify every instance's base-image volume exists before anything
            is created (MYT-421): a missing image must not become a blank
            boot disk.

            :param spec: The :class:`LibvirtSpec`.
            :param aspects: Behaviour control for the interop client.

            :raises: LvValidationError naming the missing volumes.
        """
        if len(spec.instances) == 0:
            return
        live = set(volume.name for volume in self._client.volumes.list_volumes(
            pool_name=self._config.base_image_pool, aspects=aspects))
        missing: List[str] = []
        for instance in spec.instances:
            wanted = self._config.base_image_volume_for(
                family=instance.image.family, version=instance.image.version)
            if wanted not in live:
                missing.append("{} -> {}".format(instance.name, wanted))
        if len(missing) > 0:
            err_msg_lines = ["Base-image volume(s) not found in the libvirt "
                             "base-image pool; nothing was created."]
            err_msg_lines.append("POOL: {}".format(self._config.base_image_pool))
            for entry in missing:
                err_msg_lines.append("    {}".format(entry))
            err_msg = os.linesep.join(err_msg_lines)
            raise LvValidationError(err_msg)
        return

    def check_seed_route(self, *, spec: LibvirtSpec) -> List[str]:
        """
            List the instances that need a NoCloud seed the client cannot
            deliver (MYT-084): a guard against a client older than
            codecraftai-interop-libvirt 1.4.0 (or a stand-in without
            ``volumes.upload_volume``), reported by validate.

            :param spec: The :class:`LibvirtSpec`.

            :returns: The instance names (empty when every seed is
                deliverable or none is needed).
        """
        if client_can_upload_volumes(client=self._client):
            rtnval: List[str] = []
            return rtnval
        rtnval = [instance.name for instance in spec.instances
                  if instance_needs_seed(instance=instance,
                                         keypairs=spec.keypairs)]
        return rtnval

    def apply_networks_and_pools(self, *, spec: LibvirtSpec, run_id: str,
                                 result: LvApplyResult,
                                 aspects: Any) -> None:
        """
            Define and start the run's networks.

            :param spec: The :class:`LibvirtSpec`.
            :param run_id: The provisioning run id.
            :param result: The :class:`LvApplyResult` accumulator.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        live = self._client.networks.list_networks(aspects=aspects)
        live_names: List[str] = []
        for network in live:
            live_names.append(network.name)

        for network in spec.networks:
            venue_name = resource_name_for(spec_name=network.name,
                                           run_id=run_id,
                                           legacy=self._legacy_names)
            existed = venue_name in live_names

            network_spec = network_spec_for(venue_name=venue_name,
                                            cidr=network.cidr)
            defined = self._client.networks.define_network(
                spec=network_spec, aspects=aspects
            )
            self._client.networks.start_network(name=venue_name,
                                                aspects=aspects)

            resource = ProvisionedResource(
                kind="network", name=network.name, venue_id=defined.uuid,
                attributes={"venue_name": venue_name,
                            "forward_mode": defined.forward_mode},
                tags=network.tags if network.tags is not None else {},
            )
            if existed:
                result.skipped.append(network.name)
            else:
                result.created.append(resource)
        return

    def apply_volumes(self, *, spec: LibvirtSpec, run_id: str,
                      result: LvApplyResult, aspects: Any) -> None:
        """
            Create the run's data volumes in the boot-disk pool.

            :param spec: The :class:`LibvirtSpec`.
            :param run_id: The provisioning run id.
            :param result: The :class:`LvApplyResult` accumulator.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        pool_name = self._config.boot_disk_pool
        live = self._client.volumes.list_volumes(pool_name=pool_name,
                                                 aspects=aspects)
        live_names: List[str] = []
        for volume in live:
            live_names.append(volume.name)

        for volume in spec.volumes:
            venue_name = resource_name_for(spec_name=volume.name,
                                           run_id=run_id,
                                           legacy=self._legacy_names)
            existed = venue_name in live_names

            capacity_bytes = volume.size_gb * _GIB
            volume_spec = LibvirtVolumeSpec(name=venue_name,
                                            capacity_bytes=capacity_bytes,
                                            volume_format="qcow2")
            created = self._client.volumes.create_volume(
                pool_name=pool_name, spec=volume_spec, aspects=aspects
            )

            resource = ProvisionedResource(
                kind="volume", name=volume.name, venue_id=created.path,
                attributes={"venue_name": venue_name,
                            "pool": pool_name,
                            "path": created.path,
                            "capacity_bytes": created.capacity_bytes},
                tags=volume.tags if volume.tags is not None else {},
            )
            if existed:
                result.skipped.append(volume.name)
            else:
                result.created.append(resource)
        return

    def apply_domains(self, *, spec: LibvirtSpec, run_id: str,
                      result: LvApplyResult,
                      vpn_control_plane: Optional[Any],
                      aspects: Any,
                      authkey_for: Optional[Dict[str, str]] = None) -> None:
        """
            Clone boot volumes, build seed ISOs, and define + start
            domains.

            :param spec: The :class:`LibvirtSpec`.
            :param run_id: The provisioning run id.
            :param result: The :class:`LvApplyResult` accumulator.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl
                used to mint VPN auth keys.
            :param aspects: Behaviour control for the interop client.
            :param authkey_for: Map of instance name -> minted VPN auth key.

            :returns: ``None``.

            :raises: ProvisioningOwnershipError when a domain with this
                run's name carries another run's id.
        """
        if authkey_for is None:
            authkey_for = {}
        live = self._client.domains.list_domains(aspects=aspects)
        live_by_name: Dict[str, Any] = {}
        for domain in live:
            live_by_name[domain.name] = domain

        for index, instance in enumerate(spec.instances):
            venue_name = resource_name_for(spec_name=instance.name,
                                           run_id=run_id,
                                           legacy=self._legacy_names)
            existing = live_by_name.get(venue_name, None)
            if existing is not None:
                # D42 P2: never adopt or recreate a same-named domain whose
                # embedded run id is another run's.
                embedded = self._metadata_translator.extract_run_id(
                    domain_xml=self._client.domains.get_domain_xml(
                        name=venue_name, aspects=aspects))
                if embedded != run_id:
                    raise_foreign_resource_conflict(
                        kind="domain", name=venue_name, marker=embedded,
                        run_id=run_id, venue_name="libvirt")
                drifted = self._domain_has_drifted(instance=instance,
                                                   existing=existing)
                if drifted is not True:
                    result.skipped.append(instance.name)
                    continue
                # libvirt exposes no in-place vCPU / memory reconfigure
                # API; a drifted domain is realised UPDATE-by-recreate —
                # undefine + destroy the stale domain, then redefine it
                # with the desired hardware shape.
                self._client.domains.destroy_domain(name=venue_name,
                                                    aspects=aspects)
                self._client.domains.undefine_domain(name=venue_name,
                                                     aspects=aspects)
                resource = self._create_domain(
                    spec=spec, instance=instance, run_id=run_id,
                    venue_name=venue_name, index=index,
                    authkey=authkey_for.get(instance.name, None),
                    result=result, aspects=aspects,
                )
                result.updated.append(resource)
                continue

            resource = self._create_domain(
                spec=spec, instance=instance, run_id=run_id,
                venue_name=venue_name, index=index,
                authkey=authkey_for.get(instance.name, None),
                result=result, aspects=aspects,
            )
            result.created.append(resource)
        return

    def _domain_has_drifted(self, *, instance: CloudInstance,
                            existing: Any) -> bool:
        """
            Return whether a live domain's vCPU / memory drifts from the
            spec's resolved hardware shape.

            :param instance: The neutral :class:`CloudInstance`.
            :param existing: The live :class:`LibvirtDomainInfo`.

            :returns: ``True`` when the domain has drifted.
        """
        sizing = self._domain_builder.resolve_size(size=instance.size)
        desired_vcpus = sizing["vcpus"]
        desired_memory_kib = sizing["memory_mib"] * 1024
        rtnval = (existing.vcpus != desired_vcpus
                  or existing.memory_kib != desired_memory_kib)
        return rtnval

    def _data_disk_paths_for(self, *, spec: LibvirtSpec,
                             instance: CloudInstance, run_id: str,
                             aspects: Any) -> List[str]:
        """
            Resolve the pool paths of the data volumes attached to an instance.

            ``apply_volumes`` runs before ``apply_domains`` and creates every
            spec volume in the boot-disk pool, so the created volumes are
            discoverable here.  For each ``spec.volumes`` entry whose
            ``attached_to`` names this instance, its venue-side volume is
            matched by name and its pool path collected.  Previously
            ``_create_domain`` passed ``data_disk_paths=[]`` unconditionally,
            so a declared ``attached_to`` produced a VM with no data disk and
            an orphaned volume.

            :param spec: The :class:`LibvirtSpec`.
            :param instance: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.

            :returns: The ordered list of attached data-volume pool paths.
        """
        attached_volumes = [
            volume for volume in spec.volumes
            if volume.attached_to == instance.name
        ]
        if len(attached_volumes) == 0:
            rtnval: List[str] = []
            return rtnval

        pool_name = self._config.boot_disk_pool
        live = self._client.volumes.list_volumes(pool_name=pool_name,
                                                 aspects=aspects)
        path_by_name: Dict[str, str] = {}
        for volume in live:
            path_by_name[volume.name] = volume.path

        paths: List[str] = []
        for volume in attached_volumes:
            venue_name = resource_name_for(spec_name=volume.name,
                                           run_id=run_id,
                                           legacy=self._legacy_names)
            path = path_by_name.get(venue_name, None)
            if path is not None:
                paths.append(path)

        rtnval = paths
        return rtnval

    def _create_domain(self, *, spec: LibvirtSpec, instance: CloudInstance,
                       run_id: str, venue_name: str, index: int,
                       authkey: Optional[str],
                       result: LvApplyResult,
                       aspects: Any) -> ProvisionedResource:
        """
            Clone the boot volume, build the seed ISO, and define + start
            one domain.

            :param spec: The :class:`LibvirtSpec`.
            :param instance: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param venue_name: The venue-side domain name.
            :param index: The instance's position in ``spec.instances``.
            :param authkey: The minted VPN auth key, or None.
            :param result: The :class:`LvApplyResult` accumulator.
            :param aspects: Behaviour control for the interop client.

            :returns: The :class:`ProvisionedResource` for the domain.
        """
        rendered_hostname = venue_name
        if instance.vpn_join is not None:
            rendered_hostname = render_join_hostname(
                instance=instance, index=index, run_id=run_id)
        network_name = self._network_name_for(spec=spec,
                                               instance=instance,
                                               run_id=run_id)
        boot_path = self._clone_boot_volume(instance=instance,
                                            run_id=run_id,
                                            aspects=aspects)
        seed_path = self._build_seed_iso(
            spec=spec, instance=instance, run_id=run_id,
            venue_name=venue_name, rendered_hostname=rendered_hostname,
            authkey=authkey, aspects=aspects,
        )
        data_disk_paths = self._data_disk_paths_for(
            spec=spec, instance=instance, run_id=run_id, aspects=aspects,
        )

        domain_spec = self._domain_builder.build(
            instance=instance, domain_name=venue_name, run_id=run_id,
            network_name=network_name, boot_disk_path=boot_path,
            data_disk_paths=data_disk_paths, seed_iso_path=seed_path,
        )
        defined = self._client.domains.define_domain(spec=domain_spec,
                                                     aspects=aspects)
        self._client.domains.create_domain(name=venue_name,
                                           aspects=aspects)

        resource = ProvisionedResource(
            kind="instance", name=instance.name, venue_id=defined.uuid,
            attributes={"venue_name": venue_name,
                        "uuid": defined.uuid,
                        "vcpus": defined.vcpus,
                        "memory_kib": defined.memory_kib,
                        "boot_disk": boot_path},
            tags=instance.tags if instance.tags is not None else {},
        )

        if instance.vpn_join is not None:
            result.vpn_records.append({
                "instance_name": instance.name,
                "instance_id": defined.uuid,
                "venue_name": venue_name,
                "vpn_provider": instance.vpn_join.provider,
                "vpn_hostname": rendered_hostname,
                # The control plane assigns the device id at join time; it
                # is resolved by hostname at destroy (MYT-595).
                "vpn_device_id": None,
            })
        rtnval = resource
        return rtnval

    def _network_name_for(self, *, spec: LibvirtSpec,
                          instance: CloudInstance, run_id: str) -> str:
        """
            Resolve the libvirt network name a domain's NIC connects to.

            :param spec: The :class:`LibvirtSpec`.
            :param instance: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.

            :returns: The venue-side network of the instance's ``subnet``
                (a network name, or a subnet whose ``network`` it names);
                the first spec network when nothing matches.
        """
        wanted = instance.subnet
        for subnet in spec.subnets:
            if subnet.name == wanted:
                wanted = subnet.network
                break
        for network in spec.networks:
            if network.name == wanted:
                rtnval = resource_name_for(spec_name=network.name,
                                           run_id=run_id,
                                           legacy=self._legacy_names)
                return rtnval

        for network in spec.networks:
            rtnval = resource_name_for(spec_name=network.name,
                                       run_id=run_id,
                                       legacy=self._legacy_names)
            return rtnval

        rtnval = "default"
        return rtnval

    def _clone_boot_volume(self, *, instance: CloudInstance, run_id: str,
                           aspects: Any) -> str:
        """
            Clone the instance's boot volume from a base-image volume.

            The clone is a qcow2 volume with the base-image volume as its
            backing file (copy-on-write backing chain).

            :param instance: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.

            :returns: The on-host path of the cloned boot volume.
        """
        base_volume_name = self._config.base_image_volume_for(
            family=instance.image.family, version=instance.image.version
        )
        base_volumes = self._client.volumes.list_volumes(
            pool_name=self._config.base_image_pool, aspects=aspects
        )
        backing_path: Optional[str] = None
        backing_format = "qcow2"
        for base_volume in base_volumes:
            if base_volume.name == base_volume_name:
                backing_path = base_volume.path
                backing_format = base_volume.volume_format

        if backing_path is None:
            # MYT-421: never create a blank boot disk for a missing image.
            err_msg_lines = ["Base-image volume not found in the libvirt "
                             "base-image pool."]
            err_msg_lines.append("INSTANCE: {}".format(instance.name))
            err_msg_lines.append("VOLUME: {}".format(base_volume_name))
            err_msg_lines.append("POOL: {}".format(
                self._config.base_image_pool))
            err_msg = os.linesep.join(err_msg_lines)
            raise LvValidationError(err_msg)

        boot_name = boot_volume_name_for(
            instance_spec_name=instance.name, run_id=run_id,
            legacy=self._legacy_names
        )
        capacity_bytes = 20 * _GIB

        boot_spec = LibvirtVolumeSpec(name=boot_name,
                                      capacity_bytes=capacity_bytes,
                                      volume_format="qcow2",
                                      backing_volume_path=backing_path,
                                      backing_format=backing_format)
        created = self._client.volumes.create_volume(
            pool_name=self._config.boot_disk_pool, spec=boot_spec,
            aspects=aspects,
        )
        rtnval = created.path
        return rtnval

    def _build_seed_iso(self, *, spec: LibvirtSpec,
                        instance: CloudInstance, run_id: str,
                        venue_name: str, rendered_hostname: str,
                        authkey: Optional[str],
                        aspects: Any) -> Optional[str]:
        """
            Build the cloud-init NoCloud seed ISO locally and upload it into
            its pool volume (MYT-084).

            A seed volume this run left behind (an earlier attempt that
            failed before its domain was defined, or the domain being
            recreated) is deleted first and created again at the new
            image's size, because ``upload_volume`` refuses a volume smaller
            than the image.

            :param spec: The :class:`LibvirtSpec`.
            :param instance: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param venue_name: The venue-side domain name (instance-id).
            :param rendered_hostname: The guest hostname.
            :param authkey: The minted VPN auth key, or None.
            :param aspects: Behaviour control for the interop client.

            :returns: The on-host seed-ISO path, or ``None`` when the
                domain needs no seed and the client cannot upload one.

            :raises: LvValidationError when the instance needs a seed and
                the client has no ``volumes.upload_volume`` (validate
                reports this up front).
        """
        if not client_can_upload_volumes(client=self._client):
            if instance_needs_seed(instance=instance, keypairs=spec.keypairs):
                err_msg_lines = [
                    "The instance needs a cloud-init seed, but the libvirt "
                    "client has no volumes.upload_volume; "
                    "codecraftai-interop-libvirt 1.4.0 or later is "
                    "required."]
                err_msg_lines.append("INSTANCE: {}".format(instance.name))
                err_msg = os.linesep.join(err_msg_lines)
                raise LvValidationError(err_msg)
            rtnval: Optional[str] = None
            return rtnval

        user_data = self._seed_builder.render_user_data(
            instance=instance, keypairs=spec.keypairs,
            authkey=authkey if authkey is not None else "",
            rendered_hostname=rendered_hostname,
        )
        meta_data = self._seed_builder.render_meta_data(
            instance_id=venue_name, rendered_hostname=rendered_hostname
        )
        seed_volume_name = seed_volume_name_for(
            instance_spec_name=instance.name, run_id=run_id,
            legacy=self._legacy_names
        )
        image = build_nocloud_iso(user_data=user_data, meta_data=meta_data)

        self._discard_stale_seed(seed_volume_name=seed_volume_name,
                                 aspects=aspects)
        seed_volume_spec = LibvirtVolumeSpec(name=seed_volume_name,
                                             capacity_bytes=len(image),
                                             volume_format="raw")
        created = self._client.volumes.create_volume(
            pool_name=self._config.cloudinit_pool, spec=seed_volume_spec,
            aspects=aspects,
        )
        # The builder stages the documents (and their content hash) as
        # before; the ISO itself is built in-process and uploaded.
        self._seed_builder.build(user_data=user_data, meta_data=meta_data,
                                 network_config="", iso_path=created.path)
        self._client.volumes.upload_volume(
            pool_name=self._config.cloudinit_pool, name=seed_volume_name,
            content=image, aspects=aspects,
        )
        rtnval = created.path
        return rtnval

    def _discard_stale_seed(self, *, seed_volume_name: str,
                            aspects: Any) -> None:
        """
            Delete this run's seed volume when an earlier attempt left it in
            the cloud-init pool (MYT-084).

            Only the volume named by :func:`seed_volume_name_for` for this
            run is touched: the name carries the run's token (or, for a run
            verified as legacy, its legacy suffix), which is how the venue
            owns its volumes.  The caller is about to define the domain that
            uses it, so no domain of this run has it attached.

            :param seed_volume_name: This run's seed volume name.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        pool_name = self._config.cloudinit_pool
        live = self._client.volumes.list_volumes(pool_name=pool_name,
                                                 aspects=aspects)
        if any(volume.name == seed_volume_name for volume in live):
            self._client.volumes.delete_volume(pool_name=pool_name,
                                               name=seed_volume_name,
                                               aspects=aspects)
        return
