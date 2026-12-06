"""
    .. module:: ntxdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: NtxDestroyStages — reverses apply for the Nutanix venue
               provisioner: powers off + deletes VMs, deletes volume
               groups, security policies, subnets and VPCs, and cleans up
               VPN devices.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import time

from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import delete_vpn_device

from ccai.provisioning.venues.nutanix.nutanixspec import NutanixSpec
from ccai.provisioning.venues.nutanix.nutanixvenueconfig import (
    NutanixVenueConfig
)
from ccai.provisioning.venues.nutanix.ntxcategorytranslator import (
    NtxCategoryTranslator
)
from ccai.provisioning.venues.nutanix.ntxerrors import (
    NtxDestroyTimeoutError
)
from ccai.provisioning.venues.nutanix.ntxnaming import (
    resource_name_for, run_name_suffix
)


class NtxDestroyStages:
    """
        The Nutanix destroy stages.

        Destroy reverses apply: each run-owned VM is powered off then
        deleted; the run's volume groups, Flow security policies, subnets
        and Flow VPCs are deleted; and — for any VPN-joined VM —
        ``IVPNControlPlane.delete_device`` is invoked so the VPN control
        plane does not accumulate stale device registrations.  Deleting
        an absent Prism entity is a no-op, so destroy is idempotent.
    """

    def __init__(self, *, client: Any, config: NutanixVenueConfig,
                 category_translator: Optional[
                     NtxCategoryTranslator] = None) -> None:
        """
            Construct an NtxDestroyStages.

            :param client: The Nutanix interop client.
            :param config: The :class:`NutanixVenueConfig`.
            :param category_translator: Optional
                :class:`NtxCategoryTranslator`.
        """
        self._client = client
        self._config = config
        if category_translator is not None:
            self._category_translator: NtxCategoryTranslator = (
                category_translator
            )
        else:
            self._category_translator = NtxCategoryTranslator(client=client)
        return

    def destroy(self, *, spec: Optional[NutanixSpec], run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Tear down every run-owned resource in reverse order.

            Ownership: a VM by its run-id Category; every other entity by
            its run-scoped name (the spec's names, or with no spec the
            run-scoped ``-<token>`` suffix).  Entities named the legacy
            ``<name>-<run-id[:8]>`` way carry no run marker and may be
            another venue's, so they are not matched.

            :param spec: The :class:`NutanixSpec`, or ``None`` when
                destroying from a persisted run id.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.

            :raises: ProvisioningDestroyError after the sweep when any
                delete failed (D42 P3).
        """
        sweep = DestroySweep(venue_name="nutanix")
        deleted_vm_uuids = self._destroy_vms(run_id=run_id, sweep=sweep,
                                             aspects=aspects)
        # Prism deletes VMs asynchronously and vms.delete returns no task:
        # their NICs still hold the subnets until the VMs are gone.
        sweep.run(step="wait for VM deletion",
                  func=lambda: self._wait_vms_gone(
                      vm_uuids=deleted_vm_uuids, aspects=aspects))

        self._destroy_named(
            kind="volume group", sweep=sweep,
            live=self._client.volume_groups.list(aspects=aspects),
            wanted=self._run_names(spec=spec, run_id=run_id,
                                   kind="volumes"),
            run_id=run_id, spec=spec,
            delete=lambda entity: self._client.volume_groups.delete(
                volume_group_uuid=entity.uuid, aspects=aspects))
        self._destroy_named(
            kind="security policy", sweep=sweep,
            live=self._client.security_policies.list(aspects=aspects),
            wanted=self._run_names(spec=spec, run_id=run_id,
                                   kind="security_groups"),
            run_id=run_id, spec=spec,
            delete=lambda entity: self._client.security_policies.delete(
                policy_uuid=entity.uuid, aspects=aspects))
        self._destroy_named(
            kind="subnet", sweep=sweep,
            live=self._client.subnets.list(aspects=aspects),
            wanted=self._run_names(spec=spec, run_id=run_id,
                                   kind="subnets"),
            run_id=run_id, spec=spec,
            delete=lambda entity: self._client.subnets.delete(
                subnet_uuid=entity.uuid, aspects=aspects))
        self._destroy_named(
            kind="vpc", sweep=sweep,
            live=self._client.vpcs.list(aspects=aspects),
            wanted=self._run_names(spec=spec, run_id=run_id,
                                   kind="networks"),
            run_id=run_id, spec=spec,
            delete=lambda entity: self._client.vpcs.delete(
                vpc_uuid=entity.uuid, aspects=aspects))

        sweep.run(step="deregister VPN devices",
                  func=lambda: self._cleanup_vpn_devices(
                      vpn_records=vpn_records,
                      vpn_control_plane=vpn_control_plane, aspects=aspects))
        sweep.raise_if_failed()
        return

    def _destroy_vms(self, *, run_id: str, sweep: DestroySweep,
                     aspects: Any) -> List[str]:
        """
            Power off then delete every VM carrying the run-id Category.

            :param run_id: The provisioning run id.
            :param sweep: The destroy sweep collecting failures.
            :param aspects: Behaviour control for the interop client.

            :returns: The uuids of the VMs whose delete was issued.
        """
        deleted: List[str] = []
        for vm in self._client.vms.list(aspects=aspects):
            if self._category_translator.run_id_of(vm=vm) != run_id:
                continue
            if sweep.attempt(step="delete VM {}".format(vm.name),
                             func=lambda vm=vm: self._delete_vm(
                                 vm_uuid=vm.uuid, aspects=aspects)):
                deleted.append(vm.uuid)
        rtnval = deleted
        return rtnval

    def _delete_vm(self, *, vm_uuid: str, aspects: Any) -> None:
        """
            Power off then delete one VM.

            :param vm_uuid: The VM uuid.
            :param aspects: Behaviour control for the interop client.
        """
        power_handle = self._client.vms.power_off(vm_uuid=vm_uuid,
                                                  aspects=aspects)
        power_handle.wait(aspects=aspects)
        self._client.vms.delete(vm_uuid=vm_uuid, aspects=aspects)
        return

    def _wait_vms_gone(self, *, vm_uuids: List[str], aspects: Any) -> None:
        """
            Poll until none of the deleted VMs is listed any more.

            :param vm_uuids: The uuids of the deleted VMs.
            :param aspects: Aspects (``verify_timeout`` / ``verify_interval``).

            :raises: NtxDestroyTimeoutError when a VM is still listed at the
                deadline.
        """
        pending = set(vm_uuids)
        if len(pending) == 0:
            return
        timeout_s = float(getattr(aspects, "verify_timeout", None) or 600.0)
        interval_s = float(getattr(aspects, "verify_interval", None) or 2.0)
        deadline = time.monotonic() + timeout_s
        while True:
            listed = set(vm.uuid for vm in self._client.vms.list(
                aspects=aspects))
            remaining = pending & listed
            if len(remaining) == 0:
                return
            if time.monotonic() >= deadline:
                err_msg_lines = ["Nutanix VMs were still listed after their "
                                 "delete."]
                err_msg_lines.append("VMS: {}".format(
                    ", ".join(sorted(remaining))))
                err_msg_lines.append("TIMEOUT: {}s".format(timeout_s))
                err_msg = os.linesep.join(err_msg_lines)
                raise NtxDestroyTimeoutError(err_msg)
            time.sleep(interval_s)

    @staticmethod
    def _run_names(*, spec: Optional[NutanixSpec], run_id: str,
                   kind: str) -> List[str]:
        """
            Compute the run-scoped venue names of one spec collection.

            :param spec: The :class:`NutanixSpec` or ``None``.
            :param run_id: The provisioning run id.
            :param kind: The spec collection attribute.

            :returns: The run-scoped names (empty without a spec).
        """
        if spec is None:
            rtnval: List[str] = []
            return rtnval
        rtnval = [resource_name_for(spec_name=entry.name, run_id=run_id)
                  for entry in getattr(spec, kind)]
        return rtnval

    def _destroy_named(self, *, kind: str, sweep: DestroySweep,
                       live: List[Any], wanted: List[str], run_id: str,
                       spec: Optional[NutanixSpec], delete: Any) -> None:
        """
            Delete the live entities carrying one of the run's names.

            :param kind: The entity kind, for failure messages.
            :param sweep: The destroy sweep collecting failures.
            :param live: The live entity records.
            :param wanted: The run-scoped names (with a spec).
            :param run_id: The provisioning run id.
            :param spec: The :class:`NutanixSpec` or ``None``.
            :param delete: Callable deleting one entity.
        """
        suffix = run_name_suffix(run_id=run_id)
        for entity in live:
            if spec is not None:
                owned = entity.name in wanted
            else:
                owned = entity.name.endswith(suffix)
            if not owned:
                continue
            sweep.run(step="delete {} {}".format(kind, entity.name),
                      func=lambda entity=entity: delete(entity))
        return

    def _cleanup_vpn_devices(self, *, vpn_records: List[Dict[str, Any]],
                             vpn_control_plane: Optional[Any],
                             aspects: Any) -> None:
        """
            De-register VPN devices for VPN-joined VMs.

            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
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
