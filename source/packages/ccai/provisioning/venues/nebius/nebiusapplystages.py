"""
    .. module:: nebiusapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: NebiusApplyStages — staged idempotent apply for a NebiusSpec.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []

import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.cloud.storageclass import StorageClass
from ccai.provisioning.venues.nebius.nebiusgpucluster import (
    NebiusGpuCluster
)
from ccai.provisioning.venues.nebius.nebiuserrors import (
    NebiusValidationError
)
from ccai.provisioning.venues.nebius.nebiusownership import (
    require_run_owned, run_key_name, run_vpc_name, sg_references,
    translate_rules, wait_for_task
)
from ccai.provisioning.venues.nebius.nebiusspec import NebiusSpec


# Neutral StorageClass → Nebius disk type.
_STORAGE_CLASS_MAP: Dict[StorageClass, str] = {
    StorageClass.STANDARD: "network-ssd",
    StorageClass.BALANCED: "network-ssd",
    StorageClass.PERFORMANCE: "network-ssd-io-m3",
    StorageClass.ARCHIVE: "network-hdd",
}


def map_storage_class(*, storage_class: StorageClass) -> str:
    """
        Map a neutral StorageClass to a Nebius disk type.

        :param storage_class: Neutral StorageClass member.

        :returns: Nebius disk type string.
    """
    rtnval = _STORAGE_CLASS_MAP.get(storage_class, "network-ssd")
    return rtnval


def _resolve_reference(*, ids: Dict[str, str], name: Optional[str],
                       kind: str, referrer: str) -> str:
    """
        Resolve a neutral reference to the Nebius id applied for it.

        :param ids: Neutral name -> Nebius id for the referenced kind.
        :param name: The referenced neutral name.
        :param kind: The referenced kind, for the error message.
        :param referrer: The referring resource, for the error message.

        :returns: The Nebius id.

        :raises: NebiusValidationError when the reference does not resolve
            (a spec that skipped validate, e.g. a mistyped name).
    """
    rtnval = ids.get(name, None) if name is not None else None
    if rtnval is None:
        err_msg_lines = ["A Nebius resource references an undeclared {}."
                         .format(kind)]
        err_msg_lines.append("RESOURCE: {}".format(referrer))
        err_msg_lines.append("REFERENCE: {}".format(name))
        err_msg_lines.append("DECLARED: {}".format(", ".join(sorted(ids))))
        err_msg = os.linesep.join(err_msg_lines)
        raise NebiusValidationError(err_msg)
    return rtnval


class NebiusApplyStages:
    """
        Staged idempotent apply for a NebiusSpec.

        The apply order is VPC → Subnet → Security Group → SSH keys → GPU
        Cluster → Instances → Disks → File-storage attach → Object Storage
        bucket.  Every stage reads existing run-id-labelled resources before
        creating so re-applies make no mutating calls.
    """

    def __init__(self, *, client: Any, label_translator: Any,
                 resolver: Any, user_data_renderer: Any) -> None:
        """
            Construct a NebiusApplyStages.

            :param client: The NebiusClient (or mock).
            :param label_translator: A NebiusLabelTranslator.
            :param resolver: A NebiusResolver.
            :param user_data_renderer: A NebiusUserDataRenderer.
        """
        self._client: Any = client
        self._labels: Any = label_translator
        self._resolver: Any = resolver
        self._user_data: Any = user_data_renderer
        self._gpu_cluster: NebiusGpuCluster = NebiusGpuCluster(
            client=client, label_translator=label_translator,
        )
        return

    def _find_owned(self, *, records: List[Any], run_id: str,
                    resource_name: str) -> Optional[Any]:
        """
            Find an owned record by run-id and resource-name labels.

            :param records: A list of typed Nebius records.
            :param run_id: The provisioning run identifier.
            :param resource_name: The neutral resource name.

            :returns: The matching record, or ``None``.
        """
        rtnval: Optional[Any] = None
        for record in records:
            labels = getattr(record, "labels", None)
            if labels is None:
                continue
            if labels.get("codecraftai-run-id", None) != run_id:
                continue
            if labels.get("codecraftai-resource-name", None) != resource_name:
                continue
            rtnval = record
            break
        return rtnval

    def apply_network_and_security(self, *, spec: NebiusSpec, run_id: str,
                                   aspects: Any) -> Dict[str, Any]:
        """
            Apply the VPC, subnet, security-group, and SSH-key stages.

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param aspects: Aspects.

            :returns: A dict carrying ``created``, ``skipped``, and the
                resolved ``vpc``, ``subnet``, ``sg``, ``keypair`` id maps.
        """
        from ccai.restclient.nebius.specs.nebiusvpcspec import NebiusVpcSpec
        from ccai.restclient.nebius.specs.nebiussubnetspec import (
            NebiusSubnetSpec
        )
        from ccai.restclient.nebius.specs.nebiussecuritygroupspec import (
            NebiusSecurityGroupSpec
        )

        created: List[ProvisionedResource] = []
        skipped: List[str] = []

        # VPCs: an owned VPC (current or legacy name, matched by the run-id
        # label) is reused; a new one gets a run-scoped name.  vpcs.create is
        # idempotent by name, so what it returns must carry this run's label.
        vpc_ids: Dict[str, str] = {}
        existing_vpcs = self._client.vpcs.list(project_id=spec.parent_id,
                                               aspects=aspects)
        for net in spec.networks:
            found = self._find_owned(records=existing_vpcs, run_id=run_id,
                                     resource_name=net.name)
            if found is not None:
                vpc_ids[net.name] = found.id
                skipped.append(net.name)
                continue
            labels = self._labels.base_labels(
                run_id=run_id, resource_name=net.name,
                resource_kind="network", extra=dict(net.tags),
            )
            vpc_spec = NebiusVpcSpec(
                parent_id=spec.parent_id,
                name=run_vpc_name(network_name=net.name, run_id=run_id),
                ipv4_cidr_block=net.cidr, labels=labels)
            vpc = require_run_owned(
                record=self._client.vpcs.create(spec=vpc_spec,
                                                aspects=aspects),
                run_id=run_id, kind="vpc")
            vpc_ids[net.name] = vpc.id
            created.append(ProvisionedResource(
                kind="network", name=net.name, venue_id=vpc.id,
                attributes={"vpc_id": vpc.id, "cidr": net.cidr},
            ))

        subnet_ids: Dict[str, str] = {}
        for subnet in spec.subnets:
            vpc_id = _resolve_reference(
                ids=vpc_ids, name=subnet.network, kind="network",
                referrer=subnet.name)
            existing_subnets = self._client.subnets.list(vpc_id=vpc_id,
                                                         aspects=aspects)
            found = self._find_owned(records=existing_subnets, run_id=run_id,
                                     resource_name=subnet.name)
            if found is not None:
                subnet_ids[subnet.name] = found.id
                skipped.append(subnet.name)
                continue
            labels = self._labels.base_labels(
                run_id=run_id, resource_name=subnet.name,
                resource_kind="subnet", extra=dict(subnet.tags),
            )
            subnet_spec = NebiusSubnetSpec(
                vpc_id=vpc_id, name=subnet.name,
                ipv4_cidr_block=subnet.cidr, zone_id=subnet.zone,
                labels=labels,
            )
            created_subnet = require_run_owned(
                record=self._client.subnets.create(spec=subnet_spec,
                                                   aspects=aspects),
                run_id=run_id, kind="subnet")
            subnet_ids[subnet.name] = created_subnet.id
            created.append(ProvisionedResource(
                kind="subnet", name=subnet.name,
                venue_id=created_subnet.id,
                attributes={"subnet_id": created_subnet.id,
                            "cidr": subnet.cidr},
            ))

        # Security groups carry the declared rules.  A rule naming another
        # group needs that group's id, so groups are ensured first and the
        # rules are set (or corrected) once every id is known.
        sg_ids: Dict[str, str] = {}
        sg_records: Dict[str, Any] = {}
        for sg in spec.security_groups:
            vpc_id = _resolve_reference(
                ids=vpc_ids, name=sg.network, kind="network",
                referrer=sg.name)
            existing_sgs = self._client.security_groups.list(vpc_id=vpc_id,
                                                             aspects=aspects)
            found = self._find_owned(records=existing_sgs, run_id=run_id,
                                     resource_name=sg.name)
            if found is not None:
                sg_ids[sg.name] = found.id
                sg_records[sg.name] = found
                skipped.append(sg.name)
                continue
            labels = self._labels.base_labels(
                run_id=run_id, resource_name=sg.name,
                resource_kind="security_group", extra=dict(sg.tags),
            )
            ingress: Optional[List[Dict[str, Any]]] = None
            egress: Optional[List[Dict[str, Any]]] = None
            if len(sg_references(sg=sg)) == 0:
                ingress, egress = translate_rules(sg=sg, sg_ids={})
            sg_spec = NebiusSecurityGroupSpec(
                vpc_id=vpc_id, name=sg.name, labels=labels,
                ingress_rules=ingress, egress_rules=egress,
            )
            created_sg = require_run_owned(
                record=self._client.security_groups.create(spec=sg_spec,
                                                           aspects=aspects),
                run_id=run_id, kind="security_group")
            sg_ids[sg.name] = created_sg.id
            sg_records[sg.name] = created_sg
            created.append(ProvisionedResource(
                kind="sg", name=sg.name, venue_id=created_sg.id,
                attributes={"sg_id": created_sg.id},
            ))

        for sg in spec.security_groups:
            for referenced in sg_references(sg=sg):
                _resolve_reference(ids=sg_ids, name=referenced,
                                   kind="security group", referrer=sg.name)
            ingress, egress = translate_rules(sg=sg, sg_ids=sg_ids)
            record = sg_records[sg.name]
            current_ingress = getattr(record, "ingress_rules", None) or []
            current_egress = getattr(record, "egress_rules", None) or []
            if current_ingress != ingress or current_egress != egress:
                self._client.security_groups.set_rules(
                    sg_id=record.id, ingress=ingress, egress=egress,
                    aspects=aspects)

        # SSH keys are account-wide and unlabelled: each is registered under
        # a run-scoped name, so destroy removes only keys this run added.
        keypair_ids: Dict[str, str] = {}
        existing_keys = self._client.ssh_keys.list(aspects=aspects)
        existing_key_names = set(key.name for key in existing_keys)
        for kp in spec.keypairs:
            key_name = run_key_name(keypair_name=kp.name, run_id=run_id)
            registered = self._client.ssh_keys.register(
                name=key_name, public_key=kp.public_key_material,
                aspects=aspects,
            )
            keypair_ids[kp.name] = registered.id
            if key_name in existing_key_names:
                skipped.append(kp.name)
            else:
                created.append(ProvisionedResource(
                    kind="keypair", name=kp.name, venue_id=registered.id,
                    attributes={"ssh_key_id": registered.id,
                                "ssh_key_name": key_name},
                ))

        rtnval = {
            "created": created,
            "skipped": skipped,
            "vpc": vpc_ids,
            "subnet": subnet_ids,
            "sg": sg_ids,
            "keypair": keypair_ids,
        }
        return rtnval

    def apply_instances_and_disks(self, *, spec: NebiusSpec, run_id: str,
                                  network_state: Dict[str, Any],
                                  authkey_for: Any,
                                  aspects: Any) -> Dict[str, Any]:
        """
            Apply the GPU Cluster, instance, and disk stages.

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param network_state: The dict returned by
                :meth:`apply_network_and_security`.
            :param authkey_for: Callable mapping an instance name to a VPN
                auth key (or ``None``).
            :param aspects: Aspects.

            :returns: A dict carrying ``created``, ``skipped``, and the
                ``vpn_records`` list.
        """
        from ccai.restclient.nebius.specs.nebiusvmspec import NebiusVmSpec
        from ccai.restclient.nebius.specs.nebiusdiskspec import (
            NebiusDiskSpec
        )

        created: List[ProvisionedResource] = []
        skipped: List[str] = []
        vpn_records: List[Dict[str, Any]] = []

        gpu_group_ids = self._gpu_cluster.ensure_and_attach(
            spec=spec, run_id=run_id, aspects=aspects,
        )

        subnet_ids = network_state["subnet"]
        keypair_ids = network_state["keypair"]

        existing_vms = self._client.vms.list(project_id=spec.parent_id,
                                             aspects=aspects)
        instance_ids: Dict[str, str] = {}
        for inst in spec.instances:
            preset = self._resolver.size_to_preset(
                size_hint=inst.size, accelerators=inst.accelerators,
                interconnect=inst.interconnect,
            )
            subnet_id = _resolve_reference(
                ids=subnet_ids, name=inst.subnet, kind="subnet",
                referrer=inst.name)

            found_vm = self._find_owned(records=existing_vms, run_id=run_id,
                                        resource_name=inst.name)
            if found_vm is not None:
                existing_preset = getattr(found_vm, "preset", None)
                drifted = (existing_preset is not None
                           and existing_preset != preset)
                confirm = getattr(aspects, "confirm", False)
                if drifted is True and confirm is True:
                    # Preset/platform drift is realised UPDATE-by-recreate
                    # (Nebius has no in-place preset change): terminate the
                    # existing VM and relaunch below.  The provisioner already
                    # gates destructive apply on aspects.confirm; the drift+
                    # confirm+subnet guard here means a VM is never terminated
                    # unless it can be relaunched.
                    terminate_handle = self._client.vms.terminate(
                        vm_id=found_vm.id, aspects=aspects)
                    wait_for_task(handle=terminate_handle,
                                  action="terminate VM {} for recreate".format(
                                      found_vm.id))
                else:
                    # Idempotent re-apply: the VM already exists and has not
                    # drifted (or the change is not confirmed).  vms.launch has
                    # no server-side existence check, so relaunching would
                    # duplicate a billed VM.  Reuse the found instance.
                    instance_ids[inst.name] = found_vm.id
                    skipped.append(inst.name)
                    continue

            platform = self._resolver.platform_for_preset(preset=preset)
            image_id = self._resolver.image_to_id(
                family=inst.image.family, version=inst.image.version,
                architecture=inst.image.architecture,
            )

            ssh_key_ids: List[str] = []
            if inst.keypair is not None:
                ssh_key_ids.append(_resolve_reference(
                    ids=keypair_ids, name=inst.keypair, kind="key pair",
                    referrer=inst.name))

            metadata: Dict[str, Any] = {}
            authkey = authkey_for(inst.name)
            user_data = self._user_data.render(instance=inst,
                                               authkey=authkey)
            if user_data is not None:
                metadata["user-data"] = user_data

            placement_group_id = self._gpu_cluster.placement_group_id_for(
                instance=inst, group_ids=gpu_group_ids,
            )

            labels = self._labels.base_labels(
                run_id=run_id, resource_name=inst.name,
                resource_kind="vm", extra=dict(inst.tags),
            )
            vm_spec = NebiusVmSpec(
                parent_id=spec.parent_id, name=inst.name, platform=platform,
                preset=preset, subnet_id=subnet_id, image_id=image_id,
                region_id=spec.region_id, ssh_key_ids=ssh_key_ids,
                placement_group_id=placement_group_id, metadata=metadata,
                labels=labels,
            )
            vm, handle = self._client.vms.launch(spec=vm_spec,
                                                 aspects=aspects)
            wait_for_task(handle=handle,
                          action="launch VM {}".format(inst.name))
            instance_ids[inst.name] = vm.id

            created.append(ProvisionedResource(
                kind="instance", name=inst.name, venue_id=vm.id,
                attributes={"vm_id": vm.id, "platform": platform,
                            "preset": preset,
                            "has_user_data": "user-data" in metadata},
            ))
            if inst.vpn_join is not None:
                vpn_records.append({
                    "instance_name": inst.name,
                    "instance_id": vm.id,
                    "vpn_provider": inst.vpn_join.provider,
                    "vpn_device_id": None,
                })

        for vol in spec.volumes:
            existing_disks = self._client.disks.list(
                project_id=spec.parent_id, aspects=aspects,
            )
            existed = self._find_owned(records=existing_disks, run_id=run_id,
                                       resource_name=vol.name) is not None
            if existed:
                skipped.append(vol.name)
                continue

            labels = self._labels.base_labels(
                run_id=run_id, resource_name=vol.name,
                resource_kind="disk", extra=dict(vol.tags),
            )
            disk_spec = NebiusDiskSpec(
                parent_id=spec.parent_id, name=vol.name,
                size_bytes=int(vol.size_gb) * 1_000_000_000,
                type=map_storage_class(storage_class=vol.storage_class),
                labels=labels,
            )
            target_id: Optional[str] = None
            if vol.attached_to is not None:
                target_id = _resolve_reference(
                    ids=instance_ids, name=vol.attached_to, kind="instance",
                    referrer=vol.name)
            disk, disk_handle = self._client.disks.create(spec=disk_spec,
                                                          aspects=aspects)
            # The disk must be READY before it can be attached.
            wait_for_task(handle=disk_handle,
                          action="create disk {}".format(vol.name))
            if target_id is not None:
                self._client.disks.attach(disk_id=disk.id,
                                          instance_id=target_id,
                                          aspects=aspects)
            created.append(ProvisionedResource(
                kind="volume", name=vol.name, venue_id=disk.id,
                attributes={"disk_id": disk.id, "size_gb": vol.size_gb},
            ))

        rtnval = {
            "created": created,
            "skipped": skipped,
            "vpn_records": vpn_records,
            "instance": instance_ids,
        }
        return rtnval

    def apply_storage_and_dns(self, *, spec: NebiusSpec, run_id: str,
                              compute_state: Dict[str, Any],
                              aspects: Any) -> Dict[str, Any]:
        """
            Apply the shared-filesystem attach stage.

            Shared filesystems are attach-only in v1 — an existing Nebius
            native filesystem is looked up by ``existing_id`` and a mount
            target is created per requested subnet.  Object Storage is not
            exposed by the v1 Nebius interop client; buckets are rejected at
            validate-time.

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param compute_state: The dict returned by
                :meth:`apply_instances_and_disks`.
            :param aspects: Aspects.

            :returns: A dict carrying ``created`` and ``skipped``.
        """
        from ccai.restclient.nebius.specs.nebiusmounttargetspec import (
            NebiusMountTargetSpec
        )

        created: List[ProvisionedResource] = []
        skipped: List[str] = []

        subnet_ids = compute_state.get("subnet", {})

        for sfs in spec.shared_filesystems:
            existing_fs = self._client.filesystems.get(
                filesystem_id=sfs.existing_id, aspects=aspects,
            )
            mount_targets = sfs.mount_targets if sfs.mount_targets is not None else []
            for mount in mount_targets:
                subnet_ref = mount.get("subnet", "") if isinstance(mount, dict) else getattr(mount, "subnet", "")
                subnet_id = _resolve_reference(
                    ids=subnet_ids, name=subnet_ref, kind="subnet",
                    referrer=sfs.name)
                mount_path = mount.get("mount_path", None) if isinstance(mount, dict) else getattr(mount, "mount_path", None)
                mt_spec = NebiusMountTargetSpec(
                    filesystem_id=existing_fs.id, subnet_id=subnet_id,
                    mount_path=mount_path,
                )
                self._client.mount_targets.create(spec=mt_spec,
                                                  aspects=aspects)
            created.append(ProvisionedResource(
                kind="shared_filesystem", name=sfs.name,
                venue_id=existing_fs.id,
                attributes={"filesystem_id": existing_fs.id,
                            "attach_only": True},
            ))

        rtnval = {"created": created, "skipped": skipped}
        return rtnval
