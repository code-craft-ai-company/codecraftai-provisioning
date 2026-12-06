"""
    .. module:: vsapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VsApplyStages — staged, idempotent apply for the VSphere venue
        (port-group resolution -> image resolution -> VM -> disks -> guest
        customisation -> power-on).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging
import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkey
from ccai.provisioning.venues.vsphere.vserrors import (
    VsOwnershipError, VsValidationError
)
from ccai.provisioning.venues.vsphere.vsguestcustomrenderer import (
    VsGuestCustomRenderer
)
from ccai.provisioning.venues.vsphere.vsresolver import (
    LibraryItemRef, VsResolver
)
from ccai.provisioning.venues.vsphere.vspherevenueconfig import (
    VSphereVenueConfig
)
from ccai.provisioning.venues.vsphere.vstagtranslator import (
    base_resource_tags
)


logger = logging.getLogger(__name__)


class VsApplyStages:
    """
        Idempotent apply stages for the VSphere venue.

        Each stage performs read-before-create against the venue inventory,
        keyed by the run-scoped name; an already-present resource is reused
        and reported as skipped.  Every VM the run creates carries the run's
        ownership tag (category ``codecraftai-run-id``, tag = run id), which
        is how destroy and inventory find the run's VMs (MYT-427).
    """

    def __init__(self, *, ops: Any, config: VSphereVenueConfig,
                 resolver: VsResolver,
                 guest_renderer: VsGuestCustomRenderer) -> None:
        """
            Construct a VsApplyStages.

            :param ops: A VSphereOps facade.
            :param config: The VSphereVenueConfig.
            :param resolver: A VsResolver.
            :param guest_renderer: A VsGuestCustomRenderer.
        """
        self._ops: Any = ops
        self._config: VSphereVenueConfig = config
        self._resolver: VsResolver = resolver
        self._guest_renderer: VsGuestCustomRenderer = guest_renderer
        return

    def apply_networking(self, *, spec: Any, run_id: str, aspects: Any,
                         created: List[ProvisionedResource],
                         skipped: List[str]) -> Dict[str, ProvisionedResource]:
        """
            Resolve each CloudSubnet to its pre-provisioned port group.

            The venue does not create or delete port groups (the
            restclient-vsphere 1.3 port-group API was removed): each subnet
            attaches to the existing port group named by
            ``VSphereVenueConfig.subnet_port_groups`` (or named like the
            subnet), as the XCP-ng venue does for bridges.  A resolved
            subnet is reported as skipped.

            :param spec: The VSphereSpec.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.
            :param created: Output list of newly created resources (unused;
                            nothing is created).
            :param skipped: Output list of skipped resource names.

            :returns: A mapping ``subnet_name -> ProvisionedResource``.

            :raises: :class:`VsValidationError` when a subnet's port group
                does not exist, before any VM is created.
        """
        subnet_state: Dict[str, ProvisionedResource] = {}
        if len(spec.subnets) == 0:
            return subnet_state

        existing_networks = self._ops.list_networks(aspects=aspects)
        network_by_name: Dict[str, Any] = {}
        for net in existing_networks:
            net_name = getattr(net, "name", None)
            if net_name is not None:
                network_by_name[net_name] = net

        missing: List[str] = []
        for subnet in spec.subnets:
            pg_name = self._config.port_group_for(subnet_name=subnet.name)
            net = network_by_name.get(pg_name, None)
            if net is None:
                missing.append("{} -> {}".format(subnet.name, pg_name))
                continue

            pg_id = getattr(net, "network", pg_name)
            skipped.append(subnet.name)
            resource = ProvisionedResource(
                kind="subnet", name=subnet.name, venue_id=pg_id,
                attributes={"port_group": pg_name, "network_id": pg_id,
                            "pre_provisioned": True},
                tags=base_resource_tags(
                    run_id=run_id, resource_name=subnet.name,
                    resource_kind="subnet", extra=dict(subnet.tags),
                    defaults=self._config.default_tags,
                ),
            )
            subnet_state[subnet.name] = resource

        if len(missing) > 0:
            err_msg_lines = ["The vSphere venue attaches subnets to "
                             "pre-provisioned port groups; these do not "
                             "exist."]
            for entry in missing:
                err_msg_lines.append("    SUBNET -> PORT GROUP: {}".format(
                    entry))
            err_msg_lines.append("Create the port groups in vCenter or map "
                                 "the subnets with "
                                 "VSphereVenueConfig.subnet_port_groups.")
            err_msg = os.linesep.join(err_msg_lines)
            raise VsValidationError(err_msg)

        return subnet_state

    def apply_vms(self, *, spec: Any, run_id: str, aspects: Any,
                  subnet_state: Dict[str, ProvisionedResource],
                  keypair_map: Dict[str, str],
                  vpn_control_plane: Optional[Any],
                  created: List[ProvisionedResource],
                  skipped: List[str],
                  vpn_records: List[Dict[str, Any]]
                  ) -> Dict[str, ProvisionedResource]:
        """
            Realise each CloudInstance as a VM (Content Library clone or
            VmCreateSpec build), attach extra disks, apply guest
            customisation and power it on.

            Before the first VM, the run-ownership category and the run's tag
            are ensured; each VM is tagged right after it is created.  A VM
            that already exists under the run-scoped name is reused but not
            tagged: if it does not carry the run tag (for example a VM
            created before run tagging existed) it is reported, and destroy
            leaves it in place.

            :param spec: The VSphereSpec.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.
            :param subnet_state: Mapping from apply_networking.
            :param keypair_map: Mapping ``keypair_name -> public key``.
            :param vpn_control_plane: Optional ``IVPNControlPlane``; one
                single-use key is minted per new VPN-joined VM (MYT-076).
            :param created: Output list of newly created resources.
            :param skipped: Output list of skipped resource names.
            :param vpn_records: Output list of VPN device records.

            :returns: A mapping ``instance_name -> ProvisionedResource``.

            :raises: :class:`VsOwnershipError` when the run tag cannot be
                attached to a VM the run just created.
        """
        existing_vms = self._ops.list_vms(aspects=aspects)
        existing_by_name: Dict[str, Any] = {}
        for vm in existing_vms:
            vm_name = getattr(vm, "name", None)
            if vm_name is not None:
                existing_by_name[vm_name] = vm

        instance_state: Dict[str, ProvisionedResource] = {}

        run_tag_id: Optional[str] = None
        tagged_vm_ids: List[str] = []
        if len(spec.instances) > 0:
            run_tag_id = self._ops.ensure_run_tag(run_id=run_id,
                                                  aspects=aspects)
            tagged_vm_ids = self._ops.list_tagged_vm_ids(tag_id=run_tag_id,
                                                         aspects=aspects)

        for instance in spec.instances:
            vm_name = "{}-{}".format(run_id, instance.name)

            if vm_name in existing_by_name:
                skipped.append(instance.name)
                existing_vm = existing_by_name[vm_name]
                existing_id = getattr(existing_vm, "vm", vm_name)
                if existing_id not in tagged_vm_ids:
                    logger.warning(
                        "vSphere VM %s (%s) matches run %s by name but does "
                        "not carry the run tag; it is reused, not tagged, "
                        "and destroy will leave it in place.",
                        vm_name, existing_id, run_id)
                resource = ProvisionedResource(
                    kind="instance", name=instance.name,
                    venue_id=getattr(existing_vm, "vm", vm_name),
                    attributes={"vm_name": vm_name},
                    tags=base_resource_tags(
                        run_id=run_id, resource_name=instance.name,
                        resource_kind="instance", extra=dict(instance.tags),
                        defaults=self._config.default_tags,
                    ),
                )
                instance_state[instance.name] = resource
                continue

            image_ref = self._resolver.image_to_library_or_template(
                family=instance.image.family,
                version=instance.image.version,
                architecture=instance.image.architecture,
                aspects=aspects,
            )
            hardware = self._resolver.size_to_hardware(size_hint=instance.size)
            datastore = self._resolver.pick_datastore(
                required_gb=float(hardware.disk_gb), aspects=aspects,
            )
            datastore_id = getattr(datastore, "datastore", "datastore-0")

            keypair_material: Optional[str] = None
            if instance.keypair is not None:
                keypair_material = keypair_map.get(instance.keypair, None)

            authkey = mint_vpn_authkey(instance=instance,
                                       vpn_control_plane=vpn_control_plane,
                                       aspects=aspects)
            customization = self._guest_renderer.render(
                instance=instance, keypair_material=keypair_material,
                authkey=authkey,
            )

            port_group = ""
            network_id = ""
            subnet_resource = subnet_state.get(instance.subnet, None)
            if subnet_resource is not None:
                port_group = subnet_resource.attributes.get("port_group", "")
                network_id = subnet_resource.attributes.get("network_id",
                                                            port_group)

            if isinstance(image_ref, LibraryItemRef):
                deploy_payload = self._ops.deploy_library_item(
                    item_id=image_ref.item_id,
                    target={"folder": self._config.folder,
                            "cluster": self._config.cluster,
                            "datastore": datastore_id},
                    deploy_spec={"name": vm_name,
                                 "port_group": port_group,
                                 "vcpu_count": hardware.vcpu_count,
                                 "memory_mb": hardware.memory_mb},
                    aspects=aspects,
                )
                vm_id = deploy_payload.get("resource_id", vm_name)
                provisioned_via = "content-library"
            else:
                create_payload = self._ops.create_vm(
                    spec={"name": vm_name,
                          "guest_os": instance.image.family,
                          "placement": {"folder": self._config.folder,
                                        "cluster": self._config.cluster,
                                        "datastore": datastore_id},
                          "cpu": {"count": hardware.vcpu_count},
                          "memory": {"size_mib": hardware.memory_mb},
                          "disks": [{"new_vmdk": {"capacity":
                                                  hardware.disk_gb}}],
                          "nics": [{"network": network_id}],
                          "template_vm": image_ref.vm_id},
                    aspects=aspects,
                )
                vm_id = create_payload.get("resource_id", vm_name)
                provisioned_via = "vm-create-spec"

            self._tag_created_vm(tag_id=run_tag_id, vm_id=vm_id,
                                 vm_name=vm_name, run_id=run_id,
                                 aspects=aspects)

            # The bootstrap travels as ssh_authorized_keys +
            # run_command_scripts (VmGuestCustomizationSpec has no
            # pre-rendered user-data field).
            self._ops.apply_guest_customization(
                vm_id=vm_id,
                spec=customization.to_spec_fields(),
                guest_os_family=customization.guest_os_family,
                aspects=aspects,
            )

            self._ops.power(vm_id=vm_id, action="start", aspects=aspects)

            attributes: Dict[str, Any] = {
                "vm_name": vm_name,
                "vm_id": vm_id,
                "provisioned_via": provisioned_via,
                "port_group": port_group,
                "datastore_id": datastore_id,
                "hostname": customization.hostname,
                "vcpu_count": hardware.vcpu_count,
                "memory_mb": hardware.memory_mb,
            }
            resource = ProvisionedResource(
                kind="instance", name=instance.name, venue_id=vm_id,
                attributes=attributes,
                tags=base_resource_tags(
                    run_id=run_id, resource_name=instance.name,
                    resource_kind="instance", extra=dict(instance.tags),
                    defaults=self._config.default_tags,
                ),
            )
            instance_state[instance.name] = resource
            created.append(resource)

            if instance.vpn_join is not None:
                vpn_records.append({
                    "instance_name": instance.name,
                    "vm_id": vm_id,
                    "vpn_provider": instance.vpn_join.provider,
                    "vpn_device_id": None,
                })

        return instance_state

    def _tag_created_vm(self, *, tag_id: Optional[str], vm_id: str,
                        vm_name: str, run_id: str, aspects: Any) -> None:
        """
            Attach the run tag to a VM the run just created (MYT-427).

            :param tag_id: The run tag's identifier.
            :param vm_id: The new VM's identifier.
            :param vm_name: The new VM's name.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.

            :raises: :class:`VsOwnershipError` naming the VM when the tag
                cannot be attached: the VM exists but destroy would not
                find it, so apply stops instead of carrying on silently.
        """
        try:
            self._ops.attach_run_tag(tag_id=tag_id, vm_id=vm_id,
                                     aspects=aspects)
        except Exception as xcpt:
            err_msg_lines = ["The vSphere VM was created but the run tag "
                             "could not be attached to it."]
            err_msg_lines.append("RUN: {}".format(run_id))
            err_msg_lines.append("VM: {} ({})".format(vm_name, vm_id))
            err_msg_lines.append("Destroy finds a run's VMs by this tag and "
                                 "will not remove this VM; delete it in "
                                 "vCenter or tag it, then re-apply.")
            err_msg = os.linesep.join(err_msg_lines)
            raise VsOwnershipError(err_msg) from xcpt
        return

    def apply_disks(self, *, spec: Any, run_id: str, aspects: Any,
                    instance_state: Dict[str, ProvisionedResource],
                    created: List[ProvisionedResource],
                    skipped: List[str]) -> None:
        """
            Attach additional virtual disks for each CloudStorageVolume.

            :param spec: The VSphereSpec.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.
            :param instance_state: Mapping from apply_vms.
            :param created: Output list of newly created resources.
            :param skipped: Output list of skipped resource names.
        """
        for volume in spec.volumes:
            target_vm_id: Optional[str] = None
            if volume.attached_to is not None:
                target = instance_state.get(volume.attached_to, None)
                if target is not None:
                    target_vm_id = target.attributes.get("vm_id", None)

            if target_vm_id is None:
                skipped.append(volume.name)
                continue

            datastore = self._resolver.pick_datastore(
                required_gb=float(volume.size_gb), aspects=aspects,
            )
            datastore_id = getattr(datastore, "datastore", "datastore-0")

            disk_payload = self._ops.attach_disk(
                vm_id=target_vm_id, datastore_id=datastore_id,
                size_gb=volume.size_gb, aspects=aspects,
            )
            disk_id = disk_payload.get("resource_id", volume.name)
            resource = ProvisionedResource(
                kind="volume", name=volume.name, venue_id=disk_id,
                attributes={"size_gb": volume.size_gb,
                            "datastore_id": datastore_id,
                            "attached_to_vm": target_vm_id},
                tags=base_resource_tags(
                    run_id=run_id, resource_name=volume.name,
                    resource_kind="volume", extra=dict(volume.tags),
                    defaults=self._config.default_tags,
                ),
            )
            created.append(resource)
        return
