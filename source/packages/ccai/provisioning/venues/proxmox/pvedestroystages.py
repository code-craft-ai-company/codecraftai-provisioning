"""
    .. module:: pvedestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: PveDestroyStages — stops and deletes run-owned VMs, removes
               created bridges, and de-registers VPN devices for the
               Proxmox VE venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.proxmox.pvenaming import has_run_id_tag
from ccai.provisioning.venues.proxmox.proxmoxspec import ProxmoxSpec


class PveDestroyStages:
    """
        The Proxmox VE destroy stages.

        Destroy reverses apply: it stops then deletes every VM carrying the
        run-id tag across every cluster node, deletes each VM's NoCloud seed
        ISO, and — for any VPN-joined VM — invokes
        ``IVPNControlPlane.delete_device``.  Pre-provisioned bridges are
        never touched.  Every step is attempted; failures are raised at the
        end (D42 P3).
    """

    def __init__(self, *, client: Any, apply_stages: Any) -> None:
        """
            Construct a PveDestroyStages.

            :param client: The Proxmox interop client.
            :param apply_stages: The venue's :class:`PveApplyStages`, which
                owns the VM / seed-ISO teardown used by apply's rollback.
        """
        self._client = client
        self._apply_stages = apply_stages
        return

    def destroy(self, *, spec: Optional[ProxmoxSpec], run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Stop and delete run-owned VMs and clean up VPN devices.

            :param spec: The :class:`ProxmoxSpec`, or ``None`` when
                destroying from a persisted run id.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.

            :raises: :class:`ProvisioningDestroyError` when a step failed.
        """
        # `spec` is retained for interface uniformity; destroy locates
        # owned VMs by the run-id tag, not by the spec contents.
        _ = spec

        sweep = DestroySweep(venue_name="proxmox")
        for node in self._client.nodes.list(aspects=aspects):
            vms = self._client.qemu.list_vms(node_name=node.name,
                                             aspects=aspects)
            for vm in vms:
                if has_run_id_tag(tags=vm.tags, run_id=run_id) is not True:
                    continue
                venue_name = vm.name if vm.name is not None else str(vm.vmid)
                sweep.run(
                    step="delete VM {} ({})".format(venue_name, vm.vmid),
                    func=lambda n=node.name, v=vm.vmid, name=venue_name:
                    self._apply_stages.discard_vm(
                        node_name=n, vmid=v, venue_name=name,
                        aspects=aspects))

        if vpn_control_plane is not None:
            for record in vpn_records:
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                sweep.run(
                    step="delete VPN device {}".format(device_id),
                    func=lambda d=device_id: vpn_control_plane.delete_device(
                        device_id=d, aspects=aspects))
        sweep.raise_if_failed()
        return
