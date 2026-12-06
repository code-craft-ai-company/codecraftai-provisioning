"""
    .. module:: vsdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VsDestroyStages — reverse-order teardown for the VSphere venue
        (power-off -> delete VM), with VPN device de-registration.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging
import os

from typing import Any, Dict, List

from ccai.provisioning.venues.vpncleanup import delete_vpn_device
from ccai.provisioning.venues.vsphere.vserrors import (
    VsDestroyIncompleteError
)


logger = logging.getLogger(__name__)


class VsDestroyStages:
    """
        Reverse-dependency-order teardown for the VSphere venue.

        The run's VMs are the VMs carrying the run's ownership tag
        (category ``codecraftai-run-id``, tag = run id, attached at apply;
        MYT-427), so destroy works with or without the spec.  Each is
        powered off then deleted.  When every VM delete succeeded the run
        tag is deleted too; after a failed delete it is kept, so a retry
        still finds the remaining VMs.  Port groups are pre-provisioned and
        never deleted by the venue.  VPN-joined VMs trigger an
        ``IVPNControlPlane.delete_device`` call after the VM is deleted so
        the device record does not leak in the control plane.  Every VM
        delete is attempted; failures are raised together afterwards.

        Nothing is deleted by name.  A VM named like one of the run's VMs
        but not carrying the run tag (for example a VM created before run
        tagging existed) is left in place and reported in the log.
    """

    def __init__(self, *, ops: Any) -> None:
        """
            Construct a VsDestroyStages.

            :param ops: A VSphereOps facade.
        """
        self._ops: Any = ops
        return

    def destroy(self, *, spec: Any, run_id: str, aspects: Any,
                vpn_control_plane: Any,
                vpn_records: List[Dict[str, Any]]) -> List[str]:
        """
            Tear down every VM the run owns (the VMs carrying its tag).

            :param spec: The VSphereSpec, or None (destroy from a persisted
                run id); only used to name untagged look-alike VMs in the
                report.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.
            :param vpn_control_plane: Optional IVPNControlPlane impl.
            :param vpn_records: The VPN device records captured by apply.

            :returns: A list of deleted VM identifiers (empty when the run
                tag does not exist: the run owns no VM).

            :raises: :class:`VsDestroyIncompleteError` after the sweep when a
                VM, or the run tag, could not be deleted.
        """
        deleted_vm_ids: List[str] = []
        failures: List[str] = []

        vm_name_by_id: Dict[str, str] = {}
        for vm in self._ops.list_vms(aspects=aspects):
            vm_name = getattr(vm, "name", None)
            vm_id = getattr(vm, "vm", None)
            if vm_name is not None and vm_id is not None:
                vm_name_by_id[vm_id] = vm_name

        # 1. Find the run's VMs by its tag (find, never create).
        tag_id = self._ops.find_run_tag(run_id=run_id, aspects=aspects)
        tagged_vm_ids: List[str] = []
        if tag_id is None:
            logger.warning("vSphere destroy: run %s has no run tag, so it "
                           "owns no VM; nothing deleted.", run_id)
        else:
            tagged_vm_ids = self._ops.list_tagged_vm_ids(tag_id=tag_id,
                                                         aspects=aspects)

        self._report_untagged_look_alikes(
            spec=spec, run_id=run_id, vm_name_by_id=vm_name_by_id,
            tagged_vm_ids=tagged_vm_ids)

        # 2. Power-off + delete the tagged VMs.
        for vm_id in tagged_vm_ids:
            vm_name = vm_name_by_id.get(vm_id, vm_id)
            power_error = None
            try:
                self._ops.power(vm_id=vm_id, action="stop", aspects=aspects)
            except Exception as xcpt:
                # The VM may already be stopped; the delete below decides.
                power_error = xcpt
            try:
                self._ops.delete_vm(vm_id=vm_id, aspects=aspects)
            except Exception as delete_error:
                detail = "VM {} ({}): {}".format(vm_name, vm_id, delete_error)
                if power_error is not None:
                    detail = "{} (power-off: {})".format(detail, power_error)
                failures.append(detail)
                continue
            deleted_vm_ids.append(vm_id)

        # 3. The run tag goes only once every VM is gone; with a failed
        # delete it stays so a retry still finds the remaining VMs.
        if tag_id is not None and len(failures) == 0:
            try:
                self._ops.delete_tag(tag_id=tag_id, aspects=aspects)
            except Exception as tag_error:
                failures.append("run tag {} ({}): {}".format(
                    run_id, tag_id, tag_error))

        # 4. VPN control-plane device cleanup.
        if vpn_control_plane is not None:
            for record in vpn_records:
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                delete_vpn_device(vpn_control_plane=vpn_control_plane,
                                  device_id=device_id, aspects=aspects)

        # Port groups are pre-provisioned (NEW-C4): the run never created
        # them and destroy leaves them in place.

        if len(failures) > 0:
            err_msg_lines = ["The vSphere destroy left resources behind."]
            err_msg_lines.append("RUN: {}".format(run_id))
            for entry in failures:
                err_msg_lines.append(entry)
            err_msg = os.linesep.join(err_msg_lines)
            raise VsDestroyIncompleteError(err_msg)

        rtnval = deleted_vm_ids
        return rtnval

    @staticmethod
    def _report_untagged_look_alikes(*, spec: Any, run_id: str,
                                     vm_name_by_id: Dict[str, str],
                                     tagged_vm_ids: List[str]) -> None:
        """
            Log the VMs named like the run's VMs that do not carry its tag.

            Such a VM was not created by this run as far as vCenter records
            show (most likely by a version that did not tag VMs), so it is
            left in place; the warning names it so an operator can remove
            it by hand.

            :param spec: The VSphereSpec, or None.
            :param run_id: Run identifier.
            :param vm_name_by_id: ``vm_id -> name`` of every VM.
            :param tagged_vm_ids: The VMs carrying the run tag.
        """
        if spec is not None:
            expected = set("{}-{}".format(run_id, instance.name)
                           for instance in spec.instances)
        else:
            expected = None
        prefix = "{}-".format(run_id)
        for vm_id, vm_name in sorted(vm_name_by_id.items()):
            if vm_id in tagged_vm_ids:
                continue
            if expected is not None:
                look_alike = vm_name in expected
            else:
                look_alike = vm_name.startswith(prefix)
            if look_alike:
                logger.warning(
                    "vSphere destroy: VM %s (%s) is named like a VM of run "
                    "%s but does not carry the run tag; left in place.",
                    vm_name, vm_id, run_id)
        return
