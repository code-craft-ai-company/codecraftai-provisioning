"""
    .. module:: hvapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: HvApplyStages — the staged, idempotent apply implementation
        for the Hyper-V venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional


from ccai.provisioning.venuedrivers import require_venue_driver

require_venue_driver(venue="hyperv", driver_module="ccai.interop.hyperv",
                     driver_distribution="codecraftai-interop-hyperv")

from ccai.interop.hyperv.specs.hypervadapterspec import HypervAdapterSpec
from ccai.interop.hyperv.specs.hypervswitchspec import HypervSwitchSpec
from ccai.interop.hyperv.specs.hypervvhdxspec import HypervVhdxSpec
from ccai.interop.hyperv.specs.hypervvmcreatespec import (
    HypervVmCreateSpec
)

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)

from ccai.provisioning.venues.hyperv.hvcloudinitrenderer import (
    HvCloudInitRenderer
)
from ccai.provisioning.cloudinit.nocloudisobuilder import build_iso_image
from ccai.provisioning.model.vpn.hostnametemplate import (
    render_instance_hostname
)

from ccai.provisioning.venues.hyperv.hverrors import HvValidationError
from ccai.provisioning.venues.hyperv.hvhostconfig import HvHostConfig

from ccai.provisioning.venues.hyperv.hvnotestranslator import (
    HvNotesTranslator
)
from ccai.provisioning.venues.hyperv.hvresolver import HvResolver
from ccai.provisioning.venues.runscope import raise_foreign_resource_conflict




#: Guest path of the Windows first-boot script injected into the boot VHDX.
SETUP_COMPLETE_GUEST_PATH = "Windows/Setup/Scripts/SetupComplete.cmd"


def client_can_write_host_files(*, client: Any) -> bool:
    """
        Whether the Hyper-V client can write a file on the host.

        The NoCloud ``cidata`` ISO is built locally and must be written to
        the host before it is attached.  codecraftai-interop-hyperv 1.3.0
        has no host-side write (upstream follow-up, D11 / D42); a client
        offering ``host.write_file(*, path, content, aspects)`` enables it.

        :param client: The HypervClient interop client.

        :returns: True when ``client.host.write_file`` is callable.
    """
    write = getattr(getattr(client, "host", None), "write_file", None)
    rtnval = write is not None and callable(write)
    return rtnval


def client_can_inject_vhdx_files(*, client: Any) -> bool:
    """
        Whether the Hyper-V client can place a file inside a VHDX (the
        Windows ``SetupComplete.cmd`` route); absent in interop-hyperv 1.3.0.

        :param client: The HypervClient interop client.

        :returns: True when ``client.vhdx.inject_file`` is callable.
    """
    inject = getattr(getattr(client, "vhdx", None), "inject_file", None)
    rtnval = inject is not None and callable(inject)
    return rtnval


def instance_needs_bootstrap_file(*, instance: Any, is_windows: bool) -> bool:
    """
        Whether an instance's bootstrap needs a file delivered to the host
        (a ``cidata`` ISO for Linux, ``SetupComplete.cmd`` for Windows).

        :param instance: The neutral CloudInstance.
        :param is_windows: Whether the guest is a Windows family.

        :returns: True when the instance declares bootstrap content.
    """
    if is_windows is True:
        rtnval = instance.vpn_join is not None
        return rtnval
    rtnval = (instance.keypair is not None
              or instance.vpn_join is not None
              or instance.user_data_script is not None
              or bool(instance.python_environments))
    return rtnval


def render_join_hostname(*, instance: Any, index: int, run_id: str) -> str:
    """
        Render an instance's VPN join hostname from its
        ``vpn_join.hostname_template`` (MYT-418).

        Documented template tokens: ``{name}`` (the instance name),
        ``{instance_name}`` (alias of ``{name}``), ``{index}`` (the
        instance's position in the spec) and ``{run_id}``.  Used at apply
        (guest hostname) and at destroy (VPN de-registration by hostname).

        :param instance: The neutral CloudInstance (with ``vpn_join``).
        :param index: The instance's position in ``spec.instances``.
        :param run_id: The provisioning run identifier.

        :returns: The rendered, DNS-normalised hostname.
    """
    rtnval = render_instance_hostname(instance=instance, index=index,
                                      run_id=run_id)
    return rtnval



class HvApplyStages:
    """
        Staged, idempotent apply for the Hyper-V venue.

        Stages run in dependency order: ``apply_switches`` ensures the
        VMSwitches a run needs, then ``apply_vms`` verifies the parent VHD,
        creates a differencing boot VHDX, runs ``New-VM``, sizes the VM with
        ``Set-VMProcessor`` / ``Set-VMMemory``, attaches data VHDX disks,
        connects a network adapter, encodes ownership into ``VM.Notes``,
        mounts the config-drive ISO and starts the VM.
    """

    def __init__(self, *, client: Any, host_config: HvHostConfig,
                 resolver: HvResolver, notes: HvNotesTranslator,
                 cloud_init: HvCloudInitRenderer) -> None:
        """
            Construct an HvApplyStages.

            :param client: The HypervClient interop client.
            :param host_config: The HvHostConfig for the run.
            :param resolver: The HvResolver.
            :param notes: The HvNotesTranslator.
            :param cloud_init: The HvCloudInitRenderer.
        """
        self._client: Any = client
        self._host_config: HvHostConfig = host_config
        self._resolver: HvResolver = resolver
        self._notes: HvNotesTranslator = notes
        self._cloud_init: HvCloudInitRenderer = cloud_init
        return

    def apply_switches(self, *, spec: Any, run_id: str,
                       created: List[ProvisionedResource],
                       skipped: List[str], aspects: Any
                       ) -> Dict[str, Any]:
        """
            Ensure every VMSwitch the spec's networks require.

            :param spec: The HypervSpec.
            :param run_id: The provisioning run identifier.
            :param created: The accumulating created-resource list.
            :param skipped: The accumulating skipped-name list.
            :param aspects: The AspectsRunner.

            :returns: A map of network name -> HypervVirtualSwitch record.
        """
        existing_switches: Dict[str, Any] = {}
        for switch in self._client.switches.list_switches(aspects=aspects):
            existing_switches[switch.name] = switch

        switch_state: Dict[str, Any] = {}
        for net in spec.networks:
            existed = net.name in existing_switches
            switch_type, adapter_name = self._switch_shape_for(net=net)
            switch_spec = HypervSwitchSpec(name=net.name,
                                           switch_type=switch_type,
                                           net_adapter_name=adapter_name)
            record = self._client.switches.new_switch(spec=switch_spec,
                                                      aspects=aspects)
            switch_state[net.name] = record
            if existed is True:
                skipped.append(net.name)
            else:
                created.append(ProvisionedResource(
                    kind="network", name=net.name,
                    venue_id=record.switch_id, attributes={}, tags={}))

        rtnval = switch_state
        return rtnval

    def require_owned_vms(self, *, spec: Any, run_id: str,
                          aspects: Any) -> None:
        """
            Refuse a host VM that carries a spec instance's name but not this
            run's Notes envelope: a foreign same-named VM is never adopted
            or resized (MYT-417, D42 P2).

            :param spec: The HypervSpec.
            :param run_id: The provisioning run identifier.
            :param aspects: The AspectsRunner.

            :returns: ``None``.

            :raises: ProvisioningOwnershipError for the first foreign VM.
        """
        wanted = set(inst.name for inst in spec.instances)
        for vm in self._client.vms.list_vms(aspects=aspects):
            if vm.name not in wanted:
                continue
            if self._notes.owned_by(notes_str=vm.notes, run_id=run_id):
                continue
            raise_foreign_resource_conflict(
                kind="instance", name=vm.name, marker=vm.notes,
                run_id=run_id, venue_name="hyperv")
        return

    def apply_vms(self, *, spec: Any, run_id: str,
                  switch_state: Dict[str, Any],
                  created: List[ProvisionedResource],
                  updated: List[ProvisionedResource],
                  skipped: List[str],
                  vpn_records: List[Dict[str, Any]],
                  vpn_authkeys: Dict[str, str], aspects: Any) -> None:
        """
            Realise every VM and additional data volume in the spec.

            :param spec: The HypervSpec.
            :param run_id: The provisioning run identifier.
            :param switch_state: Map of network name -> switch record.
            :param created: The accumulating created-resource list.
            :param updated: The accumulating updated-resource list.
            :param skipped: The accumulating skipped-name list.
            :param vpn_records: The accumulating VPN device-record list.
            :param vpn_authkeys: Map of instance name -> minted auth key.
            :param aspects: The AspectsRunner.

            :returns: ``None``.
        """
        # MYT-417: only this run's VMs are adopted / reconciled.
        self.require_owned_vms(spec=spec, run_id=run_id, aspects=aspects)
        existing_vms: Dict[str, Any] = {}
        for vm in self._client.vms.list_vms(aspects=aspects):
            existing_vms[vm.name] = vm


        keypair_index: Dict[str, Any] = {}
        for keypair in spec.keypairs:
            keypair_index[keypair.name] = keypair

        for index, inst in enumerate(spec.instances):
            rendered_hostname = inst.name
            if inst.vpn_join is not None:
                rendered_hostname = render_join_hostname(
                    instance=inst, index=index, run_id=run_id)
            existing = existing_vms.get(inst.name, None)
            if existing is not None:

                resized = self._reconcile_vm(inst=inst, existing=existing,
                                             aspects=aspects)
                if resized is not None:
                    updated.append(resized)
                else:
                    skipped.append(inst.name)
                self._record_vpn(instance=inst, vpn_records=vpn_records,
                                 rendered_hostname=rendered_hostname)
                continue

            self._create_vm(inst=inst, run_id=run_id,
                            switch_state=switch_state,
                            keypair_index=keypair_index,
                            vpn_authkeys=vpn_authkeys, aspects=aspects,
                            rendered_hostname=rendered_hostname)
            created.append(ProvisionedResource(
                kind="instance", name=inst.name, venue_id=inst.name,
                attributes={}, tags={}))
            self._record_vpn(instance=inst, vpn_records=vpn_records,
                             rendered_hostname=rendered_hostname)

        for vol in spec.volumes:
            vhdx_path = self._volume_path(volume_name=vol.name)
            existing_vhdx = self._client.vhdx.get_vhdx(path=vhdx_path,
                                                       aspects=aspects)
            if existing_vhdx is not None:
                skipped.append(vol.name)
                continue

            vhdx_spec = HypervVhdxSpec(path=vhdx_path,
                                       size_bytes=vol.size_gb
                                       * 1024 * 1024 * 1024,
                                       dynamic=True)
            self._client.vhdx.new_vhdx(spec=vhdx_spec, aspects=aspects)
            created.append(ProvisionedResource(
                kind="volume", name=vol.name, venue_id=vhdx_path,
                attributes={}, tags={}))

            if vol.attached_to is not None and len(vol.attached_to) > 0:
                self._client.adapters.add_vm_hard_disk(
                    name=vol.attached_to, vhdx_path=vhdx_path,
                    aspects=aspects)
        return

    def _create_vm(self, *, inst: Any, run_id: str,
                   switch_state: Dict[str, Any],
                   keypair_index: Dict[str, Any],
                   vpn_authkeys: Dict[str, str], aspects: Any,
                   rendered_hostname: Optional[str] = None) -> None:
        """
            Create and bring up a single VM.

            :param inst: The neutral CloudInstance.
            :param run_id: The provisioning run identifier.
            :param switch_state: Map of network name -> switch record.
            :param keypair_index: Map of keypair name -> CloudKeyPair.
            :param vpn_authkeys: Map of instance name -> minted auth key.
            :param aspects: The AspectsRunner.
            :param rendered_hostname: The guest hostname (defaults to the
                instance name).

            :returns: ``None``.
        """
        hardware = self._resolver.size_to_hardware(size_hint=inst.size)
        parent_vhd = self._resolver.image_to_parent_vhd(
            family=inst.image.family, version=inst.image.version,
            arch=inst.image.architecture)
        is_windows = self._resolver.is_windows_family(
            family=inst.image.family)

        boot_vhdx = self._resolver._join(root=self._host_config.vhd_root,
                                         leaf="{}-boot.vhdx".format(
                                             inst.name))
        boot_spec = HypervVhdxSpec(path=boot_vhdx,
                                   size_bytes=hardware.disk_bytes,
                                   dynamic=True, parent_path=parent_vhd)
        self._client.vhdx.new_vhdx(spec=boot_spec, aspects=aspects)

        vm_path = self._resolver._join(root=self._host_config.vm_root,
                                       leaf=inst.name)
        generation = 2
        create_spec = HypervVmCreateSpec(
            name=inst.name,
            memory_startup_bytes=hardware.memory_startup_bytes,
            generation=generation, vhd_path=boot_vhdx, path=vm_path)
        self._client.vms.new_vm(spec=create_spec, aspects=aspects)

        self._client.hardware.set_vm_processor(
            name=inst.name, count=hardware.processor_count, aspects=aspects)
        self._client.hardware.set_vm_memory(
            name=inst.name, startup_bytes=hardware.memory_startup_bytes,
            aspects=aspects)

        switch_record = switch_state.get(inst.subnet, None)
        if switch_record is None and len(switch_state) > 0:
            first_key = sorted(switch_state.keys())[0]
            switch_record = switch_state[first_key]
        if switch_record is not None:
            adapter_spec = HypervAdapterSpec(vm_name=inst.name,
                                             switch_name=switch_record.name)
            self._client.adapters.add_vm_network_adapter(spec=adapter_spec,
                                                         aspects=aspects)

        notes = self._notes.encode(neutral_tags=inst.tags, run_id=run_id)
        self._client.vms.set_vm_notes(name=inst.name, notes=notes,
                                      aspects=aspects)

        self._deliver_cloud_init(inst=inst, is_windows=is_windows,
                                 keypair_index=keypair_index,
                                 vpn_authkeys=vpn_authkeys, aspects=aspects,
                                 rendered_hostname=rendered_hostname,
                                 boot_vhdx=boot_vhdx)

        self._client.vms.start_vm(name=inst.name, aspects=aspects)
        return

    def _reconcile_vm(self, *, inst: Any,
                      existing: Any,
                      aspects: Any) -> Optional[ProvisionedResource]:
        """
            Reconcile a live VM against the spec, realising processor /
            memory drift in place via ``Set-VMProcessor`` /
            ``Set-VMMemory``.

            Hyper-V applies a processor count or startup-memory change
            only while the VM is stopped, so the VM is stopped, resized,
            and restarted.  The disruptive resize is gated behind
            ``aspects.confirm`` by the provisioner before this stage runs.

            :param inst: The neutral CloudInstance.
            :param existing: The live :class:`HypervVm` record.
            :param aspects: The AspectsRunner.

            :returns: A :class:`ProvisionedResource` when the VM was
                resized, or ``None`` when it was already in shape.
        """
        hardware = self._resolver.size_to_hardware(size_hint=inst.size)
        cpu_drift = (existing.processor_count
                     != hardware.processor_count)
        mem_drift = (existing.memory_startup_bytes
                     != hardware.memory_startup_bytes)
        if cpu_drift is not True and mem_drift is not True:
            rtnval: Optional[ProvisionedResource] = None
            return rtnval

        self._client.vms.stop_vm(name=inst.name, force=True,
                                 aspects=aspects)

        if cpu_drift is True:
            self._client.hardware.set_vm_processor(
                name=inst.name, count=hardware.processor_count,
                aspects=aspects)
        if mem_drift is True:
            self._client.hardware.set_vm_memory(
                name=inst.name,
                startup_bytes=hardware.memory_startup_bytes,
                aspects=aspects)

        self._client.vms.start_vm(name=inst.name, aspects=aspects)

        rtnval = ProvisionedResource(
            kind="instance", name=inst.name, venue_id=inst.name,
            attributes={"processor_count": hardware.processor_count,
                        "memory_startup_bytes":
                            hardware.memory_startup_bytes},
            tags={})
        return rtnval

    def _deliver_cloud_init(self, *, inst: Any, is_windows: bool,
                            keypair_index: Dict[str, Any],
                            vpn_authkeys: Dict[str, str],
                            aspects: Any,
                            rendered_hostname: Optional[str] = None,
                            boot_vhdx: Optional[str] = None) -> None:
        """
            Render the bootstrap payload of a VM and deliver it to the host
            (MYT-082): the NoCloud ``cidata`` ISO is built locally, written
            to the host and attached; a Windows ``SetupComplete.cmd`` is
            injected into the boot VHDX.  An instance without bootstrap
            content gets nothing attached.

            :param inst: The neutral CloudInstance.
            :param is_windows: Whether the guest is a Windows family.
            :param keypair_index: Map of keypair name -> CloudKeyPair.
            :param vpn_authkeys: Map of instance name -> minted auth key.
            :param aspects: The AspectsRunner.
            :param rendered_hostname: The guest hostname (defaults to the
                instance name).
            :param boot_vhdx: The VM's boot VHDX path (Windows injection).

            :returns: ``None``.

            :raises: HvValidationError when the client cannot deliver the
                payload (validate reports this before anything is created).
        """
        if not instance_needs_bootstrap_file(instance=inst,
                                             is_windows=is_windows):
            return
        self.require_bootstrap_route(instance=inst, is_windows=is_windows)

        authkey = vpn_authkeys.get(inst.name, "")
        if rendered_hostname is None or len(rendered_hostname) == 0:
            rendered_hostname = inst.name

        if is_windows is True:
            payload = self._cloud_init.build_setupcomplete(
                instance_name=inst.name, image_family=inst.image.family,
                vpn_join=inst.vpn_join, vpn_authkey=authkey,
                rendered_hostname=rendered_hostname)
            self._client.vhdx.inject_file(
                vhdx_path=boot_vhdx, guest_path=SETUP_COMPLETE_GUEST_PATH,
                content=payload.setup_complete.encode("utf-8"),
                aspects=aspects)
            return

        ssh_keys: List[str] = []
        if inst.keypair is not None:
            keypair = keypair_index.get(inst.keypair, None)
            if keypair is not None:
                ssh_keys.append(keypair.public_key_material)

        payload = self._cloud_init.build_iso(
            instance_name=inst.name, image_family=inst.image.family,
            ssh_keys=ssh_keys, user_data=inst.user_data_script,
            vpn_join=inst.vpn_join, vpn_authkey=authkey,
            rendered_hostname=rendered_hostname,
            python_environments=inst.python_environments)
        iso_path = self._resolver._join(root=self._host_config.iso_root,
                                        leaf="{}-cidata.iso".format(
                                            inst.name))
        self._client.host.write_file(
            path=iso_path, content=build_iso_image(files=payload.iso_files),
            aspects=aspects)
        self._client.adapters.add_vm_dvd_drive(name=inst.name,
                                               iso_path=iso_path,
                                               aspects=aspects)
        return

    def bootstrap_route_errors(self, *, spec: Any) -> List[Dict[str, str]]:
        """
            List the instances whose bootstrap file the client cannot
            deliver to the host (MYT-082, D42).

            :param spec: The HypervSpec.

            :returns: validate() error records (empty when deliverable).
        """
        out: List[Dict[str, str]] = []
        for inst in spec.instances:
            is_windows = self._resolver.is_windows_family(
                family=inst.image.family)
            if not instance_needs_bootstrap_file(instance=inst,
                                                 is_windows=is_windows):
                continue
            problem = self._bootstrap_route_problem(is_windows=is_windows)
            if problem is not None:
                out.append({"resource": inst.name, "error": problem})
        rtnval = out
        return rtnval

    def require_bootstrap_route(self, *, instance: Any,
                                is_windows: bool) -> None:
        """
            Raise when an instance's bootstrap file cannot be delivered.

            :param instance: The neutral CloudInstance.
            :param is_windows: Whether the guest is a Windows family.

            :returns: ``None``.

            :raises: HvValidationError
        """
        problem = self._bootstrap_route_problem(is_windows=is_windows)
        if problem is not None:
            err_msg_lines = [problem]
            err_msg_lines.append("INSTANCE: {}".format(instance.name))
            err_msg = os.linesep.join(err_msg_lines)
            raise HvValidationError(err_msg)
        return

    def _bootstrap_route_problem(self, *, is_windows: bool) -> Optional[str]:
        """
            Describe why the bootstrap file cannot be delivered, if so.

            :param is_windows: Whether the guest is a Windows family.

            :returns: The problem text, or None when a route exists.
        """
        rtnval: Optional[str] = None
        if is_windows is True:
            if not client_can_inject_vhdx_files(client=self._client):
                rtnval = ("Windows bootstrap (SetupComplete.cmd for the "
                          "vpn_join) needs a VHDX file-injection primitive "
                          "that codecraftai-interop-hyperv does not offer "
                          "yet (upstream follow-up).")
        elif not client_can_write_host_files(client=self._client):
            rtnval = ("Linux bootstrap (SSH keys, vpn_join, Python "
                      "environments or a user-data script) needs the "
                      "cloud-init cidata ISO written to the Hyper-V host, "
                      "and codecraftai-interop-hyperv offers no host-side "
                      "file write yet (upstream follow-up, D11).")
        return rtnval

    def _record_vpn(self, *, instance: Any,
                    vpn_records: List[Dict[str, Any]],
                    rendered_hostname: Optional[str] = None) -> None:
        """
            Append a VPN device record when an instance carries vpn_join.

            :param instance: The neutral CloudInstance.
            :param vpn_records: The accumulating VPN device-record list.
            :param rendered_hostname: The join hostname.

            :returns: ``None``.
        """
        if instance.vpn_join is None:
            return
        vpn_records.append({
            "instance_name": instance.name,
            "vpn_provider": instance.vpn_join.provider,
            "vpn_hostname": rendered_hostname,
            "vpn_device_id": None,
        })
        return

    def _switch_shape_for(self, *, net: Any) -> Any:
        """
            Resolve the VMSwitch type and physical adapter for a network.

            A network with a host external adapter configured maps to an
            External switch; otherwise an Internal switch is used.

            :param net: The neutral CloudNetwork.

            :returns: A (switch_type, net_adapter_name) tuple.
        """
        adapter_name = self._host_config.external_adapter_name
        if adapter_name is not None and len(adapter_name) > 0:
            rtnval = ("External", adapter_name)
            return rtnval
        rtnval = ("Internal", None)
        return rtnval

    def _volume_path(self, *, volume_name: str) -> str:
        """
            Resolve the host VHDX path for an additional data volume.

            :param volume_name: The neutral volume name.

            :returns: The host VHDX path string.
        """
        rtnval = self._resolver._join(root=self._host_config.vhd_root,
                                      leaf="{}-data.vhdx".format(volume_name))
        return rtnval
