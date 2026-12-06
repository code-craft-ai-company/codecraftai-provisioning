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


import os

from typing import Any, Dict, List

from ccai.provisioning.venues.vpncleanup import delete_vpn_device
from ccai.provisioning.venues.vsphere.vserrors import (
    VsDestroyIncompleteError, VsValidationError
)


class VsDestroyStages:
    """
        Reverse-dependency-order teardown for the VSphere venue.

        VMs are powered off then deleted.  Port groups are pre-provisioned
        and never deleted by the venue.  VPN-joined VMs trigger an
        ``IVPNControlPlane.delete_device`` call after the VM is deleted so
        the device record does not leak in the control plane.  Every VM
        delete is attempted; failures are raised together afterwards.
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
            Tear down every owned resource for the run.

            :param spec: The VSphereSpec.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.
            :param vpn_control_plane: Optional IVPNControlPlane impl.
            :param vpn_records: The VPN device records captured by apply.

            :returns: A list of deleted VM identifiers.

            :raises: :class:`VsValidationError` when ``spec`` is ``None``
                (the run's VMs are identified from the spec);
                :class:`VsDestroyIncompleteError` after the sweep when a VM
                could not be deleted.
        """
        deleted_vm_ids: List[str] = []

        if spec is None:
            # Returning here reported a destroyed run while its VMs kept
            # running.  Ownership is not yet persisted on vCenter objects
            # (no tag-create call in restclient-vsphere 1.3), so a spec-less
            # destroy cannot identify the run's VMs: refuse.
            err_msg_lines = ["The vSphere destroy needs the run's spec to "
                             "identify its VMs."]
            err_msg_lines.append("RUN: {}".format(run_id))
            err_msg_lines.append("Construct the provisioner with the spec "
                                 "the run was applied with.")
            err_msg = os.linesep.join(err_msg_lines)
            raise VsValidationError(err_msg)

        failures: List[str] = []

        # 1. Power-off + delete VMs.
        existing_vms = self._ops.list_vms(aspects=aspects)
        vm_by_name: Dict[str, Any] = {}
        for vm in existing_vms:
            vm_name = getattr(vm, "name", None)
            if vm_name is not None:
                vm_by_name[vm_name] = vm

        vm_name_to_instance: Dict[str, str] = {}
        for instance in spec.instances:
            vm_name = "{}-{}".format(run_id, instance.name)
            vm_name_to_instance[vm_name] = instance.name

        for vm_name, instance_name in vm_name_to_instance.items():
            vm = vm_by_name.get(vm_name, None)
            if vm is None:
                continue
            vm_id = getattr(vm, "vm", vm_name)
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

        # 2. VPN control-plane device cleanup.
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
