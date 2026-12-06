"""
    .. module:: xendestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: XenDestroyStages — shuts down and destroys run-owned VMs (with
        their VDIs) and de-registers VPN devices for the XCP-ng venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import delete_vpn_device

from ccai.provisioning.venues.xcpng.xennaming import (
    legacy_volume_name_for, run_vdi_description, volume_name_for
)

from ccai.provisioning.venues.xcpng.xentagtranslator import (
    XenTagTranslator
)
from ccai.provisioning.venues.xcpng.xcpngspec import XcpngSpec


class XenDestroyStages:
    """
        The XCP-ng destroy stages.

        Destroy reverses apply: it cleanly shuts down every VM whose
        ``other_config`` carries the run id, destroys those VMs together with
        the additional VDIs the run attached, and — for any VPN-joined VM —
        invokes ``IVPNControlPlane.delete_device`` so the VPN control plane
        does not accumulate stale device registrations.  XCP-ng networks are
        pool-administrator-managed; the venue never created one, so destroy
        never removes one.
    """

    def __init__(self, *, client: Any) -> None:
        """
            Construct an XenDestroyStages.

            :param client: The :class:`XenClient`.
        """
        self._client = client
        self._translator = XenTagTranslator()
        return

    def destroy(self, *, spec: Optional[XcpngSpec], run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Tear down every run-owned VM and clean up VPN devices.

            :param spec: The :class:`XcpngSpec`, or None when destroying
                         from a persisted run id.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :raises: ProvisioningDestroyError after the sweep when a VM or
                disk could not be removed (D42 P3).
        """
        sweep = DestroySweep(venue_name="xcpng")
        owned_vms = self._owned_vms(run_id=run_id, aspects=aspects)

        for vm in owned_vms:
            sweep.run(step="tear down VM {}".format(vm.name_label),
                      func=lambda vm=vm: self.teardown_run_vm(
                          vm=vm, run_id=run_id, spec=spec, aspects=aspects))

        sweep.run(step="deregister VPN devices",
                  func=lambda: self._cleanup_vpn_devices(
                      vpn_records=vpn_records,
                      vpn_control_plane=vpn_control_plane, aspects=aspects))
        sweep.raise_if_failed()
        return

    def _owned_vms(self, *, run_id: str, aspects: Any) -> List[Any]:
        """
            Enumerate the VMs whose ``other_config`` carries the run id.

            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.

            :returns: The list of run-owned XenVm records.
        """
        owned: List[Any] = []
        for vm in self._client.Vms.list(aspects=aspects):
            if self._translator.run_id_of(vm_record=vm) == run_id:
                owned.append(vm)
        rtnval = owned
        return rtnval

    def teardown_run_vm(self, *, vm: Any, run_id: str,
                        spec: Optional[XcpngSpec], aspects: Any) -> None:
        """
            Clean-shutdown then destroy a run VM and the disks the run made
            for it.

            XAPI ``VM.destroy`` leaves the VM's VDIs behind.  The run's disks
            are the cloned root disk and the data VDIs the run created; see
            :meth:`_run_vdi_uuids`.  A CD / Floppy VBD's VDI (a shared
            install / tools ISO) is never deleted; neither is any other
            attached VDI.

            :param vm: The XenVm record to tear down.
            :param run_id: The provisioning run id.
            :param spec: The :class:`XcpngSpec` (volume names), or ``None``.
            :param aspects: Behaviour control for the interop client.
        """
        if vm.power_state != "Halted":
            shutdown_handle = self._client.Vms.clean_shutdown(
                vm_uuid=vm.uuid, aspects=aspects)
            if shutdown_handle is not None:
                shutdown_handle.wait(aspects=aspects)

        vdi_uuids = self._run_vdi_uuids(vm_uuid=vm.uuid, run_id=run_id,
                                        spec=spec, aspects=aspects)

        self._client.Vms.destroy(vm_uuid=vm.uuid, aspects=aspects)

        for vdi_uuid in vdi_uuids:
            self._client.Vdi.delete(vdi_uuid=vdi_uuid, aspects=aspects)
        return

    def _run_vdi_uuids(self, *, vm_uuid: str, run_id: str,
                       spec: Optional[XcpngSpec], aspects: Any) -> List[str]:
        """
            Return the uuids of the run's VDIs attached to a VM (MYT-604).

            The VBD ``type`` (codecraftai-interop-xen 1.4.0) decides:

            * ``CD`` / ``Floppy``: skipped (an ISO is shared, not cloned);
            * ``Disk``: the cloned root disk (``bootable`` or userdevice
              ``"0"``), or a data disk whose VDI carries one of the run's
              name_labels (current or legacy) or the run's
              ``name_description``;
            * any other type: skipped.

            A record without a type (``""``) falls back to the inference
            used before 1.4.0: a VDI in an ISO SR is skipped, and the disk
            is the run's when its VBD is bootable or its VDI carries a run
            label / description.

            :param vm_uuid: The VM uuid.
            :param run_id: The provisioning run id.
            :param spec: The :class:`XcpngSpec`, or ``None``.
            :param aspects: Behaviour control for the interop client.

            :returns: The VDI uuids to delete after the VM.
        """
        vbds = [vbd for vbd in self._client.Vbds.list(vm_uuid=vm_uuid,
                                                     aspects=aspects)
                if vbd.vdi_uuid is not None and len(vbd.vdi_uuid) > 0
                and vbd.type not in ("CD", "Floppy")]
        if len(vbds) == 0:
            rtnval: List[str] = []
            return rtnval

        # Only an untyped record needs the ISO-SR inference.
        iso_srs = set()
        if any(vbd.type == "" for vbd in vbds):
            iso_srs = set(sr.uuid
                          for sr in self._client.Sr.list(aspects=aspects)
                          if (sr.type or "").lower() == "iso")
        vdis_by_uuid = dict((vdi.uuid, vdi) for vdi in self._client.Vdi.list(
            aspects=aspects))

        run_labels = set()
        if spec is not None:
            for volume in spec.volumes:
                run_labels.add(volume_name_for(spec_name=volume.name,
                                               run_id=run_id))
                run_labels.add(legacy_volume_name_for(spec_name=volume.name,
                                                      run_id=run_id))
        run_description = run_vdi_description(run_id=run_id)

        out: List[str] = []
        for vbd in vbds:
            vdi = vdis_by_uuid.get(vbd.vdi_uuid, None)
            if vdi is None:
                continue
            carries_run_marker = (vdi.name_label in run_labels
                                  or vdi.name_description == run_description)
            if vbd.type == "":
                if vdi.sr_uuid in iso_srs:
                    continue
                is_run_disk = vbd.bootable is True or carries_run_marker
            else:
                is_root_disk = (vbd.bootable is True
                                or vbd.userdevice == "0")
                is_run_disk = vbd.is_disk and (is_root_disk
                                               or carries_run_marker)
            if is_run_disk:
                out.append(vdi.uuid)
        rtnval = out
        return rtnval

    @staticmethod
    def _cleanup_vpn_devices(*, vpn_records: List[Dict[str, Any]],
                             vpn_control_plane: Optional[Any],
                             aspects: Any) -> None:
        """
            De-register VPN devices for the run's VPN-joined VMs.

            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.
        """
        if vpn_control_plane is None:
            return

        for record in vpn_records:
            device_id = record.get("vpn_device_id", None)
            if device_id is None or len(str(device_id)) == 0:
                continue
            delete_vpn_device(vpn_control_plane=vpn_control_plane,
                              device_id=device_id, aspects=aspects)
        return
