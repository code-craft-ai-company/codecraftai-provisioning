"""
    .. module:: hetznerdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: HetznerDestroyStages — reverse-order teardown of owned state.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import (
    delete_vpn_device, deregister_devices_by_hostname
)

from ccai.provisioning.venues.hetzner.hetznerlabeltranslator import (
    HetznerLabelTranslator
)
from ccai.provisioning.venues.hetzner.hetznerspec import HetznerSpec
from ccai.provisioning.venues.hetzner.hetzneruserdatarenderer import (
    HetznerUserDataRenderer
)


def _labels_of(obj: Any) -> Dict[str, str]:
    """
        Read the ``labels`` dict off an hcloud-shaped object.

        :param obj: An hcloud resource object.

        :returns: The labels dict (empty when absent).
    """
    labels = getattr(obj, "labels", None)
    if labels is None:
        rtnval: Dict[str, str] = {}
        return rtnval
    rtnval = dict(labels)
    return rtnval


class HetznerDestroyStages:
    """
        Reverse-order teardown of every Hetzner resource owned by a run.

        Destroy order: DNS -> Server -> VPN device -> Volume -> SSH Key ->
        Firewall -> Network.  Servers go first: Hetzner detaches a server's
        volumes when the server is deleted, and a volume that is still
        attached cannot be deleted (MYT-593).  Every step is attempted and
        the failures are raised together afterwards (D42 P3).
    """

    def __init__(self, *, client: Any,
                 dns_client: Optional[Any] = None,
                 vpn_control_plane: Optional[Any] = None) -> None:
        """
            Construct a HetznerDestroyStages.

            :param client: An hcloud Client (or mock).
            :param dns_client: Optional Hetzner DNS API client (or mock).
            :param vpn_control_plane: Optional IVPNControlPlane impl.
        """
        self._client: Any = client
        self._dns_client: Optional[Any] = dns_client
        self._vpn_control_plane: Optional[Any] = vpn_control_plane
        return

    def destroy(self, *, spec: Optional[HetznerSpec], run_id: str,
                aspects: Any,
                vpn_records: List[Dict[str, Any]]) -> None:
        """
            Tear down every owned resource for the run in reverse order.

            :param spec: The HetznerSpec (used for DNS records).
            :param run_id: Run identifier.
            :param aspects: ProvisioningAspects.
            :param vpn_records: VPN-device records captured at apply time.

            :raises: ProvisioningDestroyError after the sweep when any
                delete failed.
        """
        selector = HetznerLabelTranslator.label_selector(run_id=run_id)
        sweep = DestroySweep(venue_name="hetzner")

        # 1. DNS records.
        if spec is not None and self._dns_client is not None:
            for record in spec.dns_records:
                sweep.run(step="dns {}".format(record.name),
                          func=lambda record=record: self._dns_client.delete_records(
                              zone_name=record.zone, name=record.name))

        # 2. Servers (their volumes are detached by the deletion).
        servers = sweep.run(step="list servers", func=lambda: self._owned(
            collection=self._client.servers, selector=selector, run_id=run_id))
        for server in servers or []:
            sweep.run(step="server {}".format(getattr(server, "name", "")),
                      func=lambda server=server: self._client.servers.delete(
                          server=server))

        # 3. VPN devices: by the join hostnames recomputed from the spec
        #    (durable across processes, MYT-595) plus any device id the
        #    integration layer recorded.
        if self._vpn_control_plane is not None:
            if spec is not None:
                hostnames = [
                    HetznerUserDataRenderer.render_join_hostname(
                        instance=inst, index=index, run_id=run_id)
                    for index, inst in enumerate(spec.instances)
                    if inst.vpn_join is not None]
                deregister_devices_by_hostname(
                    vpn_control_plane=self._vpn_control_plane,
                    hostnames=hostnames, aspects=aspects)
            for record in vpn_records:
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                delete_vpn_device(
                    vpn_control_plane=self._vpn_control_plane,
                    device_id=device_id, aspects=aspects)

        # 4. Volumes: detach only those still attached, then delete.
        volumes = sweep.run(step="list volumes", func=lambda: self._owned(
            collection=self._client.volumes, selector=selector, run_id=run_id))
        for volume in volumes or []:
            sweep.run(step="volume {}".format(getattr(volume, "name", "")),
                      func=lambda volume=volume: self._delete_volume(
                          volume=volume))

        # 5. SSH keys, 6. firewalls, 7. networks.
        for kind, collection, keyword in (
                ("ssh_key", self._client.ssh_keys, "ssh_key"),
                ("firewall", self._client.firewalls, "firewall"),
                ("network", self._client.networks, "network")):
            owned = sweep.run(step="list {}s".format(kind),
                              func=lambda collection=collection: self._owned(
                                  collection=collection, selector=selector,
                                  run_id=run_id))
            for obj in owned or []:
                sweep.run(
                    step="{} {}".format(kind, getattr(obj, "name", "")),
                    func=lambda collection=collection, keyword=keyword, obj=obj:
                        collection.delete(**{keyword: obj}))

        sweep.raise_if_failed()
        return

    def _delete_volume(self, *, volume: Any) -> None:
        """
            Detach a volume when it is still attached, then delete it.

            :param volume: The live hcloud volume.
        """
        if getattr(volume, "server", None) is not None:
            self._client.volumes.detach(volume=volume)
        self._client.volumes.delete(volume=volume)
        return

    @classmethod
    def _owned(cls, *, collection: Any, selector: str,
               run_id: str) -> List[Any]:
        """
            List the run-owned objects in an hcloud resource collection.

            :param collection: An hcloud resource collection (e.g.
                                ``client.servers``).
            :param selector: The label-selector query string.
            :param run_id: Run identifier (for a defensive re-check).

            :returns: A list of owned hcloud objects.
        """
        objects = collection.get_all(label_selector=selector)
        owned: List[Any] = []
        for obj in objects:
            if HetznerLabelTranslator.belongs_to_run(
                    labels=_labels_of(obj), run_id=run_id):
                owned.append(obj)
        rtnval = owned
        return rtnval
