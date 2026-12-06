"""
    .. module:: pveapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: PveApplyStages — the networking, firewall, and VM apply
               stages for the Proxmox VE venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkey
from ccai.provisioning.venues.proxmox.pvecloudinitrenderer import (
    PveCloudInitRenderer, PveCloudInitSeed
)
from ccai.provisioning.venues.proxmox.pveerrors import PveValidationError
from ccai.provisioning.venues.proxmox.pvenaming import (
    OWNER_TAG, cidata_iso_name, has_run_id_tag, run_id_tag, run_vm_for,
    vm_name_for
)
from ccai.provisioning.venues.proxmox.pveresolver import PveResolver
from ccai.provisioning.venues.proxmox.pvetagtranslator import (
    PveTagTranslator
)
from ccai.provisioning.venues.proxmox.proxmoxspec import ProxmoxSpec

from ccai.restclient.proxmox.specs.proxmoxvmclonespec import (
    ProxmoxVmCloneSpec
)
from ccai.restclient.proxmox.specs.proxmoxdiskspec import ProxmoxDiskSpec


# The base VMID the venue allocates clones from; each new VM takes the
# lowest free id at or above this floor.
_VMID_FLOOR: int = 9000

# The CD slot the NoCloud seed ISO is attached to.  Templates prepared for
# Proxmox cloud-init usually carry their cloud-init drive on ide2; the seed
# replaces it so the guest sees a single ``cidata`` source.
CIDATA_SLOT: str = "ide2"

# Neutral protocol -> Proxmox firewall ``proto`` (``None`` = any protocol).
_PVE_PROTOCOLS: Dict[str, Optional[str]] = {
    "tcp": "tcp", "udp": "udp", "icmp": "icmp", "icmpv6": "ipv6-icmp",
    "all": None,
}


def instance_bridge(*, spec: ProxmoxSpec, inst: CloudInstance
                    ) -> Optional[str]:
    """
        Return the bridge an instance's NIC joins: the network its subnet
        names (a subnet of a network, or the network itself).

        :param spec: The :class:`ProxmoxSpec`.
        :param inst: The neutral :class:`CloudInstance`.

        :returns: The bridge name, or ``None`` when the instance names no
            subnet.
    """
    if inst.subnet is None or len(inst.subnet) == 0:
        rtnval: Optional[str] = None
        return rtnval
    for subnet in spec.subnets:
        if subnet.name == inst.subnet:
            rtnval = subnet.network
            return rtnval
    rtnval = inst.subnet
    return rtnval


def seed_iso_volid(*, storage: str, filename: str) -> str:
    """
        Return the volume id Proxmox gives an ISO uploaded to a storage.

        :param storage: The storage the ISO is on.
        :param filename: The ISO file name.

        :returns: The volume id ``<storage>:iso/<filename>``.
    """
    rtnval = "{}:iso/{}".format(storage, filename)
    return rtnval


def with_property(*, value: str, key: str, setting: str) -> str:
    """
        Set one ``key=value`` entry of a Proxmox property string (``net0``).

        :param value: The property string.
        :param key: The entry key.
        :param setting: The entry value.

        :returns: The updated property string.
    """
    entries = [part for part in value.split(",") if len(part) > 0]
    replaced = False
    out: List[str] = []
    for entry in entries:
        name, _, _ = entry.partition("=")
        if name == key:
            out.append("{}={}".format(key, setting))
            replaced = True
        else:
            out.append(entry)
    if replaced is not True:
        out.append("{}={}".format(key, setting))
    rtnval = ",".join(out)
    return rtnval


def find_missing_bridges(*, client: Any, spec: ProxmoxSpec,
                         resolver: PveResolver, aspects: Any) -> List[str]:
    """
        List the pre-provisioned bridges the spec needs that a node lacks.

        Bridges are pre-provisioned (D42): every spec network, and every
        instance's bridge, must exist on the default node and on each node
        a VM lands on.

        :param client: The Proxmox client.
        :param spec: The :class:`ProxmoxSpec`.
        :param resolver: The :class:`PveResolver`.
        :param aspects: Behaviour control for the client.

        :returns: ``"<node>:<bridge>"`` entries, empty when all exist.
    """
    wanted: Dict[str, List[str]] = {}

    def want(node: Optional[str], bridge: Optional[str]) -> None:
        if node is None or bridge is None:
            return
        bridges = wanted.setdefault(node, [])
        if bridge not in bridges:
            bridges.append(bridge)
        return

    for network in spec.networks:
        want(resolver.default_node, network.name)
    for inst in spec.instances:
        node = resolver.resolve_node(instance=inst)
        want(node, instance_bridge(spec=spec, inst=inst))
        for network in spec.networks:
            want(node, network.name)

    missing: List[str] = []
    for node, bridges in wanted.items():
        live = set()
        for entry in client.networks.list_node_networks(node_name=node,
                                                        aspects=aspects):
            live.add(entry.iface)
        for bridge in bridges:
            if bridge not in live:
                missing.append("{}:{}".format(node, bridge))
    rtnval = missing
    return rtnval


def raise_missing_bridges(*, missing: List[str]) -> None:
    """
        Raise for pre-provisioned bridges that do not exist.

        :param missing: ``"<node>:<bridge>"`` entries.

        :returns: ``None``.

        :raises: :class:`PveValidationError` when ``missing`` is not empty.
    """
    if len(missing) == 0:
        return
    err_msg_lines = ["Proxmox networks are pre-provisioned bridges; the "
                     "venue does not create them (creating one reloads the "
                     "node's whole network configuration)."]
    err_msg_lines.append("MISSING (node:bridge):")
    for entry in missing:
        err_msg_lines.append("    {}".format(entry))
    err_msg = os.linesep.join(err_msg_lines)
    raise PveValidationError(err_msg)


class PveApplyResult:
    """
        Accumulator carrying the created / updated / skipped resources
        produced by the Proxmox apply stages plus the VPN-device records
        the destroy stage must clean up.
    """

    def __init__(self) -> None:
        """
            Construct an empty PveApplyResult.
        """
        self.created: List[ProvisionedResource] = []
        self.updated: List[ProvisionedResource] = []
        self.skipped: List[str] = []
        self.vpn_records: List[Dict[str, Any]] = []
        return


class PveApplyStages:
    """
        The Proxmox VE apply stages.

        Apply checks the pre-provisioned bridges, then per VM: render the
        NoCloud seed -> clone-from-template -> tag -> disk attach -> seed
        ISO upload and CD attach -> NIC on the bridge -> firewall rules and
        options -> power-on.  A failure after the clone deletes the clone.
        Every stage is idempotent: a resource already realised in shape is
        a SKIP and no mutating call is issued.
    """

    def __init__(self, *, client: Any, resolver: PveResolver,
                 cloud_init_renderer: Optional[PveCloudInitRenderer] = None,
                 iso_storage: str = "local") -> None:
        """
            Construct a PveApplyStages.

            :param client: The Proxmox interop client.
            :param resolver: The :class:`PveResolver`.
            :param cloud_init_renderer: Optional :class:`PveCloudInitRenderer`;
                defaults to a fresh renderer.
            :param iso_storage: The storage (``content`` including ``iso``)
                the NoCloud seed ISOs are uploaded to.
        """
        self._client = client
        self._resolver = resolver
        self._iso_storage: str = iso_storage
        if cloud_init_renderer is not None:
            self._cloud_init_renderer = cloud_init_renderer
        else:
            self._cloud_init_renderer = PveCloudInitRenderer()
        return

    def apply_networking(self, *, spec: ProxmoxSpec, result: PveApplyResult,
                          aspects: Any) -> None:
        """
            Check that every CloudNetwork's pre-provisioned bridge exists.

            Bridges are pre-provisioned (D42, like XCP-ng): they are never
            created or deleted, and are reported as skipped.

            :param spec: The :class:`ProxmoxSpec`.
            :param result: The :class:`PveApplyResult` accumulator.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.

            :raises: :class:`PveValidationError` when a bridge is missing.
        """
        missing = find_missing_bridges(client=self._client, spec=spec,
                                       resolver=self._resolver,
                                       aspects=aspects)
        raise_missing_bridges(missing=missing)
        for network in spec.networks:
            result.skipped.append(network.name)
        return

    def apply_vms(self, *, spec: ProxmoxSpec, run_id: str,
                  result: PveApplyResult,
                  vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Clone, configure, tag, and power-on each VM idempotently.

            :param spec: The :class:`ProxmoxSpec`.
            :param run_id: The provisioning run id.
            :param result: The :class:`PveApplyResult` accumulator.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl used
                to mint VPN auth keys.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        live_by_name = self._live_vms_by_name(run_id=run_id, aspects=aspects)
        used_vmids = self._used_vmids(aspects=aspects)

        for inst in spec.instances:
            venue_name = vm_name_for(spec_name=inst.name, run_id=run_id)
            existing = run_vm_for(live_by_name=live_by_name,
                                  spec_name=inst.name, run_id=run_id)

            node = self._resolver.resolve_node(instance=inst)
            if node is None:
                continue

            if existing is not None:
                drifted = self._vm_has_drifted(inst=inst, existing=existing)
                if drifted is not True:
                    result.skipped.append(inst.name)
                    self._record_vpn(inst=inst, vmid=existing.vmid,
                                     result=result)
                    continue
                # Proxmox exposes no public in-place vCPU / memory
                # reconfigure on the interop client; a drifted VM is
                # realised UPDATE-by-recreate — stop + destroy the stale
                # VM, then re-clone it at the desired hardware shape.
                self._recreate_vm(spec=spec, inst=inst, run_id=run_id,
                                  venue_name=venue_name, node=node,
                                  existing=existing, used_vmids=used_vmids,
                                  result=result,
                                  vpn_control_plane=vpn_control_plane,
                                  aspects=aspects)
                continue

            resource = self._provision_vm(
                spec=spec, inst=inst, run_id=run_id, venue_name=venue_name,
                node=node, used_vmids=used_vmids,
                vpn_control_plane=vpn_control_plane, result=result,
                aspects=aspects,
            )
            result.created.append(resource)
        return

    def _vm_has_drifted(self, *, inst: CloudInstance,
                        existing: Any) -> bool:
        """
            Return whether a live VM's cores / memory drifts from the
            spec's resolved hardware shape.

            :param inst: The neutral :class:`CloudInstance`.
            :param existing: The live :class:`ProxmoxVmStatus`.

            :returns: ``True`` when the VM has drifted.
        """
        hardware = self._resolver.size_to_hardware(size_hint=inst.size)
        drifted = False
        if existing.cpus is not None:
            if int(existing.cpus) != hardware.cores:
                drifted = True
        if existing.maxmem is not None:
            desired_bytes = hardware.memory_mb * 1024 * 1024
            if int(existing.maxmem) != desired_bytes:
                drifted = True
        rtnval = drifted
        return rtnval

    def _recreate_vm(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                     run_id: str, venue_name: str, node: str,
                     existing: Any, used_vmids: set,
                     result: PveApplyResult,
                     vpn_control_plane: Optional[Any],
                     aspects: Any) -> None:
        """
            Realise a drifted VM UPDATE-by-recreate — stop + destroy the
            stale VM, then re-clone it at the desired hardware shape.

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param venue_name: The venue-side VM name.
            :param node: The node hosting the VM.
            :param existing: The live :class:`ProxmoxVmStatus`.
            :param used_vmids: The mutable in-use VMID set.
            :param result: The :class:`PveApplyResult` accumulator.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        existing_name = existing.name if existing.name is not None \
            else venue_name
        self.discard_vm(node_name=node, vmid=existing.vmid,
                        venue_name=existing_name, aspects=aspects)
        used_vmids.discard(existing.vmid)

        resource = self._provision_vm(
            spec=spec, inst=inst, run_id=run_id, venue_name=venue_name,
            node=node, used_vmids=used_vmids,
            vpn_control_plane=vpn_control_plane, result=result,
            aspects=aspects,
        )
        result.updated.append(resource)
        return

    def _provision_vm(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                      run_id: str, venue_name: str, node: str,
                      used_vmids: set,
                      vpn_control_plane: Optional[Any],
                      result: PveApplyResult,
                      aspects: Any) -> ProvisionedResource:
        """
            Clone, configure, tag, and power-on a single VM.

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.
            :param venue_name: The venue-side VM name.
            :param node: The node hosting the VM.
            :param used_vmids: The mutable in-use VMID set.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param result: The :class:`PveApplyResult` accumulator.
            :param aspects: Behaviour control for the interop client.

            :returns: The :class:`ProvisionedResource` for the VM.
        """
        image_resolution = self._resolver.image_to_template_or_url(
            image=inst.image
        )
        hardware = self._resolver.size_to_hardware(size_hint=inst.size)

        # Render the seed before anything is created, so a rendering
        # failure leaves nothing behind.
        # One single-use key per new VPN-joined VM (MYT-076); a vpn_join
        # without a control plane raises ConfigurationError, before any
        # clone exists.
        authkey = mint_vpn_authkey(instance=inst,
                                   vpn_control_plane=vpn_control_plane,
                                   aspects=aspects) or ""
        seed = self._cloud_init_renderer.render_seed(
            instance=inst, keypairs=spec.keypairs,
            rendered_hostname=venue_name, authkey=authkey,
        )

        new_vmid = self._next_vmid(used_vmids=used_vmids)
        used_vmids.add(new_vmid)

        tags = self._compose_tags(inst=inst, run_id=run_id)
        # The run id goes into the clone's description with the clone
        # call itself, so even a clone whose tagging fails names its run.
        clone_spec = ProxmoxVmCloneSpec(
            newid=new_vmid, name=venue_name, full=True,
            target_node=node,
            storage=self._resolver.pick_storage(
                required_gb=hardware.disk_gb, node=node
            ),
            description="ccai {}".format(run_id),
            extra={"cores": hardware.cores, "memory": hardware.memory_mb},
        )
        clone_handle = self._client.qemu.clone_vm(
            node_name=node, source_vmid=image_resolution.template_vmid,
            spec=clone_spec, aspects=aspects,
        )
        clone_handle.wait(aspects=aspects)

        configured = False
        try:
            self._configure_clone(spec=spec, inst=inst, node=node,
                                  vmid=new_vmid, venue_name=venue_name,
                                  tags=tags, seed=seed, aspects=aspects)
            configured = True
        finally:
            if configured is not True:
                # No exception is caught: the failure propagates once the
                # half-configured clone (and its seed ISO) is gone.
                self.discard_vm(node_name=node, vmid=new_vmid,
                                venue_name=venue_name, aspects=aspects)

        resource = ProvisionedResource(
            kind="instance", name=inst.name,
            venue_id=str(new_vmid),
            attributes={"vmid": new_vmid, "node": node,
                        "venue_name": venue_name,
                        "cores": hardware.cores,
                        "memory_mb": hardware.memory_mb},
            tags=inst.tags if inst.tags is not None else {},
        )
        self._record_vpn(inst=inst, vmid=new_vmid, result=result)
        rtnval = resource
        return rtnval

    def _configure_clone(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                         node: str, vmid: int, venue_name: str,
                         tags: List[str], seed: Optional[PveCloudInitSeed],
                         aspects: Any) -> None:
        """
            Tag, configure and power on a freshly cloned VM.

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param node: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param venue_name: The venue-side VM name.
            :param tags: The Proxmox tag list.
            :param seed: The rendered NoCloud seed, or ``None``.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        self._client.qemu.set_tags(node_name=node, vmid=vmid,
                                   tags=tags, aspects=aspects)

        self._apply_disks(spec=spec, inst=inst, node=node,
                          vmid=vmid, aspects=aspects)

        if seed is not None:
            self._attach_seed(node=node, vmid=vmid, venue_name=venue_name,
                              seed=seed, aspects=aspects)

        if inst.subnet is not None and len(inst.subnet) > 0:
            self._client.qemu.set_ip_config(
                node_name=node, vmid=vmid, slot="ipconfig0",
                value="ip=dhcp", aspects=aspects,
            )

        has_groups = self._attach_firewall(spec=spec, inst=inst, node=node,
                                           vmid=vmid, aspects=aspects)
        self._configure_nic(spec=spec, inst=inst, node=node, vmid=vmid,
                            firewall=has_groups, aspects=aspects)

        start_handle = self._client.qemu.start_vm(
            node_name=node, vmid=vmid, aspects=aspects
        )
        start_handle.wait(aspects=aspects)
        return

    def _attach_seed(self, *, node: str, vmid: int, venue_name: str,
                     seed: PveCloudInitSeed, aspects: Any) -> None:
        """
            Upload the VM's NoCloud seed ISO as ``iso`` content and attach
            it as a CD on :data:`CIDATA_SLOT`.

            The upload's import task, when Proxmox starts one, is waited on
            before the ISO is attached.

            :param node: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param venue_name: The venue-side VM name.
            :param seed: The rendered seed.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        filename = cidata_iso_name(vm_name=venue_name)
        self.delete_seed_iso(node_name=node, venue_name=venue_name,
                             aspects=aspects)
        upload_handle = self._client.storage.upload_iso(
            node_name=node, storage=self._iso_storage, filename=filename,
            payload=seed.iso_image, aspects=aspects)
        if upload_handle is not None:
            upload_handle.wait(aspects=aspects)
        volid = seed_iso_volid(storage=self._iso_storage, filename=filename)
        self._client.qemu.update_vm_config(
            node_name=node, vmid=vmid,
            changes={CIDATA_SLOT: "{},media=cdrom".format(volid)},
            aspects=aspects)
        return

    def delete_seed_iso(self, *, node_name: str, venue_name: str,
                        aspects: Any) -> bool:
        """
            Delete a VM's NoCloud seed ISO when the storage holds it.

            :param node_name: The node the ISO storage is on.
            :param venue_name: The venue-side VM name.
            :param aspects: Behaviour control for the interop client.

            :returns: ``True`` when an ISO was deleted.
        """
        volid = seed_iso_volid(storage=self._iso_storage,
                               filename=cidata_iso_name(vm_name=venue_name))
        # The storage is listed first: delete_volume raises for a volume
        # that is already gone.
        volumes = self._client.storage.list_storage_content(
            node_name=node_name, storage=self._iso_storage, content="iso",
            aspects=aspects)
        present = [volume.volid for volume in volumes]
        if volid not in present:
            rtnval = False
            return rtnval
        delete_handle = self._client.storage.delete_volume(
            node_name=node_name, storage=self._iso_storage, volid=volid,
            aspects=aspects)
        if delete_handle is not None:
            delete_handle.wait(aspects=aspects)
        rtnval = True
        return rtnval

    def discard_vm(self, *, node_name: str, vmid: int, venue_name: str,
                   aspects: Any) -> None:
        """
            Stop and delete a VM and its seed ISO.

            :param node_name: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param venue_name: The venue-side VM name.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        stop_handle = self._client.qemu.stop_vm(node_name=node_name,
                                                vmid=vmid, aspects=aspects)
        if stop_handle is not None:
            stop_handle.wait(aspects=aspects, raise_on_failure=False)
        destroy_handle = self._client.qemu.destroy_vm(node_name=node_name,
                                                      vmid=vmid,
                                                      aspects=aspects)
        if destroy_handle is not None:
            destroy_handle.wait(aspects=aspects, raise_on_failure=False)
        self.delete_seed_iso(node_name=node_name, venue_name=venue_name,
                             aspects=aspects)
        return

    def _configure_nic(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                       node: str, vmid: int, firewall: bool,
                       aspects: Any) -> None:
        """
            Put ``net0`` on the instance's bridge, with the NIC firewall
            switched on when security groups are attached.

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param node: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param firewall: Whether the NIC firewall is enabled.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        bridge = instance_bridge(spec=spec, inst=inst)
        if bridge is None and firewall is not True:
            return
        config = self._client.qemu.get_vm_config(node_name=node, vmid=vmid,
                                                 aspects=aspects)
        current = str(config.get("net0", "virtio"))
        desired = current
        if bridge is not None:
            desired = with_property(value=desired, key="bridge",
                                    setting=bridge)
        if firewall is True:
            desired = with_property(value=desired, key="firewall",
                                    setting="1")
        if desired != current or "net0" not in config:
            self._client.qemu.update_vm_config(node_name=node, vmid=vmid,
                                               changes={"net0": desired},
                                               aspects=aspects)
        return

    def _apply_disks(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                     node: str, vmid: int, aspects: Any) -> None:
        """
            Attach every CloudStorageVolume bound to an instance.

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param node: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.
        """
        slot_index = 1
        for volume in spec.volumes:
            if volume.attached_to != inst.name:
                continue
            storage = self._resolver.pick_storage(
                required_gb=volume.size_gb, node=node
            )
            disk_spec = ProxmoxDiskSpec(
                slot="scsi{}".format(slot_index), storage=storage,
                size_gb=volume.size_gb,
            )
            self._client.qemu.attach_disk(node_name=node, vmid=vmid,
                                          spec=disk_spec, aspects=aspects)
            slot_index = slot_index + 1
        return

    def _attach_firewall(self, *, spec: ProxmoxSpec, inst: CloudInstance,
                         node: str, vmid: int, aspects: Any) -> bool:
        """
            Attach the firewall rules of every bound CloudSecurityGroup and
            switch the VM firewall on (``enable=1``, inbound ``DROP``;
            outbound ``DROP`` too when egress rules are declared).

            :param spec: The :class:`ProxmoxSpec`.
            :param inst: The neutral :class:`CloudInstance`.
            :param node: The node hosting the VM.
            :param vmid: The numeric VM identifier.
            :param aspects: Behaviour control for the interop client.

            :returns: ``True`` when security groups are attached.
        """
        instance_groups = inst.security_groups
        if instance_groups is None or len(instance_groups) == 0:
            rtnval = False
            return rtnval

        from ccai.restclient.proxmox.specs.proxmoxfirewallrulespec import (
            ProxmoxFirewallRuleSpec
        )

        has_egress = False
        for sg in spec.security_groups:
            if sg.name not in instance_groups:
                continue
            for rule in self._security_group_rules(sg=sg):
                if rule["type"] == "out":
                    has_egress = True
                rule_spec = ProxmoxFirewallRuleSpec(
                    action=rule["action"], rule_type=rule["type"],
                    enable=True, proto=rule["proto"], dport=rule["dport"],
                    source=rule.get("source", None),
                    dest=rule.get("dest", None),
                    comment="ccai sg {}".format(sg.name),
                )
                self._client.firewall.add_vm_firewall_rule(
                    node_name=node, vmid=vmid, spec=rule_spec,
                    aspects=aspects,
                )

        options = {"enable": 1, "policy_in": "DROP",
                   "policy_out": "DROP" if has_egress else "ACCEPT"}
        self._client.firewall.set_vm_firewall_options(node_name=node,
                                                      vmid=vmid,
                                                      options=options,
                                                      aspects=aspects)
        rtnval = True
        return rtnval

    @staticmethod
    def _rule_ports(*, entry: Any) -> tuple:
        """
            Map a neutral rule's protocol and ports to Proxmox ``proto`` /
            ``dport`` (``dport`` only for TCP and UDP).

            :param entry: A neutral ingress or egress rule.

            :returns: ``(proto, dport)``; either may be ``None``.
        """
        protocol = str(getattr(entry, "protocol", "tcp")).lower()
        proto = _PVE_PROTOCOLS.get(protocol, protocol)
        dport: Optional[str] = None
        if proto in ("tcp", "udp"):
            from_port = getattr(entry, "from_port", 0)
            to_port = getattr(entry, "to_port", from_port)
            if from_port == to_port:
                dport = str(from_port)
            else:
                dport = "{}:{}".format(from_port, to_port)
        rtnval = (proto, dport)
        return rtnval

    @staticmethod
    def _security_group_rules(*, sg: Any) -> List[Dict[str, Any]]:
        """
            Translate a CloudSecurityGroup into Proxmox firewall rule dicts.

            One rule per declared CIDR (a Proxmox rule carries a single
            source / dest).  Peer-group rules (``source_sg`` / ``dest_sg``)
            are refused by validate and never reach this point.

            :param sg: The neutral :class:`CloudSecurityGroup`.

            :returns: A list of rule dicts.
        """
        rules: List[Dict[str, Any]] = []
        for entry in getattr(sg, "ingress_rules", None) or []:
            proto, dport = PveApplyStages._rule_ports(entry=entry)
            for cidr in getattr(entry, "source_cidrs", None) or []:
                rules.append({"action": "ACCEPT", "type": "in",
                              "proto": proto, "dport": dport,
                              "source": cidr})
        for entry in getattr(sg, "egress_rules", None) or []:
            proto, dport = PveApplyStages._rule_ports(entry=entry)
            for cidr in getattr(entry, "dest_cidrs", None) or []:
                rules.append({"action": "ACCEPT", "type": "out",
                              "proto": proto, "dport": dport,
                              "dest": cidr})
        rtnval = rules
        return rtnval

    def _compose_tags(self, *, inst: CloudInstance, run_id: str) -> List[str]:
        """
            Compose the Proxmox tag list for a VM.

            :param inst: The neutral :class:`CloudInstance`.
            :param run_id: The provisioning run id.

            :returns: The ordered Proxmox tag-string list.
        """
        tags: List[str] = [OWNER_TAG, run_id_tag(run_id=run_id)]
        neutral = inst.tags if inst.tags is not None else {}
        for encoded in PveTagTranslator.to_pve(neutral_tags=neutral):
            tags.append(encoded)
        return tags

    @staticmethod
    def _record_vpn(*, inst: CloudInstance, vmid: int,
                    result: PveApplyResult) -> None:
        """
            Record a VPN-device entry for a VPN-joined instance.

            :param inst: The neutral :class:`CloudInstance`.
            :param vmid: The numeric VM identifier.
            :param result: The :class:`PveApplyResult` accumulator.

            :returns: ``None``.
        """
        if inst.vpn_join is None:
            return
        result.vpn_records.append({
            "instance_name": inst.name,
            "vmid": vmid,
            "vpn_provider": inst.vpn_join.provider,
            "vpn_device_id": inst.name,
        })
        return

    def _live_vms_by_name(self, *, run_id: str,
                          aspects: Any) -> Dict[str, Any]:
        """
            List run-owned VMs across every node, keyed by venue-side name.

            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.

            :returns: A dict of venue-side VM name to VM-status record.
        """
        rtnval: Dict[str, Any] = {}
        for node in self._client.nodes.list(aspects=aspects):
            for vm in self._client.qemu.list_vms(node_name=node.name,
                                                 aspects=aspects):
                if has_run_id_tag(tags=vm.tags, run_id=run_id) is not True:
                    continue
                if vm.name is not None:
                    rtnval[vm.name] = vm
        return rtnval

    def _used_vmids(self, *, aspects: Any) -> set:
        """
            Collect every VMID in use across the cluster.

            :param aspects: Behaviour control for the interop client.

            :returns: A set of in-use numeric VMIDs.
        """
        used: set = set()
        for node in self._client.nodes.list(aspects=aspects):
            for vm in self._client.qemu.list_vms(node_name=node.name,
                                                 aspects=aspects):
                used.add(vm.vmid)
        rtnval = used
        return rtnval

    @staticmethod
    def _next_vmid(*, used_vmids: set) -> int:
        """
            Return the lowest free VMID at or above the venue floor.

            :param used_vmids: The set of in-use VMIDs.

            :returns: A free numeric VMID.
        """
        candidate = _VMID_FLOOR
        while candidate in used_vmids:
            candidate = candidate + 1
        rtnval = candidate
        return rtnval
