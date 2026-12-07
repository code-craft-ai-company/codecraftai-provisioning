"""
    .. module:: hvdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: HvDestroyStages — reverse-order teardown for the Hyper-V venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional


from ccai.provisioning.venues.hyperv.hvhostconfig import HvHostConfig
from ccai.provisioning.venues.hyperv.hvnotestranslator import (
    HvNotesTranslator
)
from ccai.provisioning.venues.hyperv.hvresolver import HvResolver
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.hyperv.hvapplystages import (
    boot_vhdx_path, data_vhdx_path, delete_cidata_iso, render_join_hostname
)
from ccai.provisioning.venues.vpncleanup import (
    delete_vpn_device, deregister_devices_by_hostname
)


class HvDestroyStages:
    """
        Reverse-order teardown for the Hyper-V venue.

        ``destroy`` removes run-id-owned VMs (``Stop-VM -Force`` then
        ``Remove-VM``), deletes their boot VHDX and cidata ISO and the
        run's data VHDX disks, removes run-owned VMSwitches, and
        de-registers VPN devices through an injected ``IVPNControlPlane``
        after the VMs are gone.
    """

    def __init__(self, *, client: Any, host_config: HvHostConfig,
                 resolver: HvResolver, notes: HvNotesTranslator) -> None:
        """
            Construct an HvDestroyStages.

            :param client: The HypervClient interop client.
            :param host_config: The HvHostConfig for the run.
            :param resolver: The HvResolver.
            :param notes: The HvNotesTranslator.
        """
        self._client: Any = client
        self._host_config: HvHostConfig = host_config
        self._resolver: HvResolver = resolver
        self._notes: HvNotesTranslator = notes
        return

    def destroy(self, *, spec: Any, run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Any, aspects: Any,
                created_networks: List[str] = None,
                created_volumes: List[str] = None,
                created_cidata: List[str] = None) -> None:
        """
            Tear down every run-id-owned resource in reverse apply order.

            Switches and data VHDX disks have no run-ownership marker, and
            apply reuses (never creates) a switch or disk that already exists.
            Destroy therefore removes only the switches and data disks this run
            actually created — passed in as ``created_networks`` /
            ``created_volumes`` from the apply result.  Anything not on those
            lists (a shared External switch, a pre-existing disk) is left
            untouched: under-cleanup is preferable to severing networking for
            unrelated VMs.

            The cidata ISO (``<iso_root>\\<name>-cidata.iso``, which can
            hold the minted VPN auth key) is deleted with
            ``host.delete_file`` after its VM is removed (D49).  It is
            deleted for every run-owned VM this destroy removed, and for a
            name in ``created_cidata`` (ISOs an apply of this run wrote,
            from the ownership record) when no VM of that name is left on
            the host: that covers a re-run after an earlier destroy removed
            the VM but failed on the ISO.  A recorded name whose VM still
            exists is skipped: it is in use, or another run's VM now owns
            the name.  A missing file is not an error, so a second destroy
            is safe.  A failed delete is a sweep failure like any other.

            :param spec: The HypervSpec (used to bound switch/disk removal).
            :param run_id: The provisioning run identifier.
            :param vpn_records: VPN device records recorded by apply.
            :param vpn_control_plane: Optional IVPNControlPlane impl.
            :param aspects: The AspectsRunner.
            :param created_networks: Names of switches this run created.
            :param created_volumes: Names of data volumes this run created.
            :param created_cidata: Names of VMs whose cidata ISO an apply of
                this run wrote to the host.

            :returns: ``None``.
        """
        owned_networks = set(created_networks or [])
        owned_volumes = set(created_volumes or [])
        # D42 P3: every step runs; failures are collected and raised as one
        # ProvisioningDestroyError after the sweep.
        sweep = DestroySweep(venue_name="hyperv")

        owned_vm_names: List[str] = []
        host_vm_names = set()
        for vm in self._client.vms.list_vms(aspects=aspects):
            host_vm_names.add(vm.name)
            if self._notes.owned_by(notes_str=vm.notes, run_id=run_id):
                owned_vm_names.append(vm.name)

        for vm_name in owned_vm_names:
            self._remove_vm(vm_name=vm_name, sweep=sweep, aspects=aspects)

        # D49: an ISO this run recorded whose VM is already gone (an earlier
        # destroy removed the VM, then failed on the ISO).
        for vm_name in (created_cidata or []):
            if vm_name in owned_vm_names or vm_name in host_vm_names:
                continue
            self._delete_iso(vm_name=vm_name, sweep=sweep, aspects=aspects)

        if spec is not None:
            for vol in spec.volumes:
                # Only delete a data disk this run created; a reused/pre-existing
                # VHDX (e.g. an existing_id-backed data disk) is left in place.
                if vol.name not in owned_volumes:
                    continue
                # The path is built inside the step, so a name that is not a
                # plain file name part is a recorded refusal, never a delete.
                sweep.run(step="volume {}".format(vol.name),
                          func=lambda name=vol.name:
                          self._client.vhdx.delete_vhdx(
                              path=data_vhdx_path(
                                  resolver=self._resolver,
                                  host_config=self._host_config,
                                  volume_name=name),
                              aspects=aspects))

        # De-register VPN devices durably: each VPN-joined instance joins the
        # tailnet under the hostname apply rendered from its vpn_join
        # hostname_template (MYT-418/595), recomputable from the spec here;
        # device ids recorded in this process are removed too.
        self._deregister_vpn(spec=spec, run_id=run_id,
                             vpn_records=vpn_records,
                             vpn_control_plane=vpn_control_plane,
                             sweep=sweep, aspects=aspects)

        if spec is not None:
            for net in spec.networks:
                # Only remove a switch this run created.  apply marks a
                # pre-existing switch (e.g. a shared External switch) as
                # skipped, not created, so it never appears here and is never
                # destroyed out from under unrelated VMs.
                if net.name not in owned_networks:
                    continue
                sweep.run(step="switch {}".format(net.name),
                          func=lambda name=net.name:
                          self._client.switches.remove_switch(
                              name=name, aspects=aspects))

        sweep.raise_if_failed()
        return

    def _remove_vm(self, *, vm_name: str, sweep: DestroySweep,
                   aspects: Any) -> None:
        """
            Stop and remove one VM, then delete its boot VHDX and its
            cidata ISO.

            :param vm_name: The VM name.
            :param sweep: The DestroySweep collecting failures.
            :param aspects: The AspectsRunner.

            :returns: ``None``.
        """
        def _stop_and_remove() -> bool:
            self._client.vms.stop_vm(name=vm_name, force=True,
                                     aspects=aspects)
            self._client.vms.remove_vm(name=vm_name, aspects=aspects)
            rtnval = True
            return rtnval

        removed = sweep.run(step="vm {}".format(vm_name),
                            func=_stop_and_remove)
        if removed is not True:
            # The boot disk and the cidata ISO are still in use by the VM;
            # leave them (the VM step failure is already recorded).
            return
        # The VM name comes from the host: the path is built (and checked)
        # inside the step, so an unsafe name is a recorded refusal.
        sweep.run(step="boot vhdx {}".format(vm_name),
                  func=lambda: self._client.vhdx.delete_vhdx(
                      path=boot_vhdx_path(resolver=self._resolver,
                                          host_config=self._host_config,
                                          instance_name=vm_name),
                      aspects=aspects))
        self._delete_iso(vm_name=vm_name, sweep=sweep, aspects=aspects)
        return

    def _delete_iso(self, *, vm_name: str, sweep: DestroySweep,
                    aspects: Any) -> None:
        """
            Delete a VM's cidata ISO from the host as one sweep step (D49).
            The path comes from the same helper apply used to write it.  A
            missing file is not an error; a failure is recorded and the
            remaining steps still run.

            :param vm_name: The VM name the ISO was built for.
            :param sweep: The DestroySweep collecting failures.
            :param aspects: The AspectsRunner.

            :returns: ``None``.
        """
        sweep.run(step="cidata iso {}".format(vm_name),
                  func=lambda: delete_cidata_iso(
                      client=self._client, resolver=self._resolver,
                      host_config=self._host_config, instance_name=vm_name,
                      aspects=aspects))
        return

    def _deregister_vpn(self, *, spec: Any, run_id: str,
                        vpn_records: List[Dict[str, Any]],
                        vpn_control_plane: Any, sweep: DestroySweep,
                        aspects: Any) -> None:
        """
            De-register the run's VPN devices by rendered hostname, plus any
            device ids recorded in this process.

            :param spec: The HypervSpec (or None).
            :param run_id: The provisioning run identifier.
            :param vpn_records: VPN device records recorded by apply.
            :param vpn_control_plane: Optional IVPNControlPlane impl.
            :param sweep: The DestroySweep collecting failures.
            :param aspects: The AspectsRunner.

            :returns: ``None``.
        """
        if vpn_control_plane is None:
            return
        hostnames: List[str] = []
        if spec is not None:
            for index, inst in enumerate(spec.instances):
                if inst.vpn_join is None:
                    continue
                hostnames.append(render_join_hostname(
                    instance=inst, index=index, run_id=run_id))
                # D42 P1: runs applied before MYT-418 joined under the raw
                # template text; their devices are matched too.
                legacy = inst.vpn_join.hostname_template
                if legacy not in hostnames:
                    hostnames.append(legacy)
        for record in vpn_records:
            hostname: Optional[str] = record.get("vpn_hostname", None)
            if hostname is not None and hostname not in hostnames:
                hostnames.append(hostname)
        deleted = sweep.run(
            step="vpn devices",
            func=lambda: deregister_devices_by_hostname(
                vpn_control_plane=vpn_control_plane, hostnames=hostnames,
                aspects=aspects))
        already = set(deleted or [])
        for record in vpn_records:
            device_id = record.get("vpn_device_id", None)
            if device_id is None or device_id in already:
                continue
            sweep.run(step="vpn device {}".format(device_id),
                      func=lambda dev=device_id: delete_vpn_device(
                          vpn_control_plane=vpn_control_plane,
                          device_id=dev, aspects=aspects))
        return
