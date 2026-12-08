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
    client_aspects, require_run_owned, run_key_name, run_resource_name,
    run_vpc_name, sg_references, translate_rules, wait_for_task
)
from ccai.provisioning.venues.nebius.nebiuspreflight import (
    filesystem_mounts, missing_filesystems, mounts_cloud_init
)
from ccai.provisioning.venues.nebius.nebiusspec import NebiusSpec


# Neutral volume sizes are GiB: Nebius disk sizes are whole blocks of
# block_size_bytes (a power of two, at least 4096; nebius/compute/v1/
# disk.proto), which a decimal-GB byte count (e.g. 100 * 10**9) is not.
_GIB = 1024 ** 3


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


def _rules_match(*, record: Any, ingress: List[Dict[str, Any]],
                 egress: List[Dict[str, Any]]) -> bool:
    """
        Return whether a security group already holds exactly the wanted
        rules.

        Rules are compared the way ``SecurityGroupsGroup.set_rules`` matches
        them (``nebiussecurityrulespec.rule_identity``: direction, access,
        protocol, CIDRs, peer group, ports), so a group that matches needs no
        ``set_rules`` call.

        :param record: A ``NebiusSecurityGroup`` read with its rules
            (``security_groups.get``), whose rule lists hold
            ``NebiusSecurityRule`` models.
        :param ingress: The wanted flat ingress rule dicts.
        :param egress: The wanted flat egress rule dicts.

        :returns: ``True`` when nothing would change.
    """
    from ccai.restclient.nebius.specs.nebiussecurityrulespec import (
        rule_identity, wanted_rules
    )

    wanted = sorted(set(
        rule_identity(wire=wire, direction=direction,
                      compare_priority=False, compare_type=False)
        for direction, wire in wanted_rules(ingress=ingress, egress=egress)))

    have: List[str] = []
    current = list(getattr(record, "ingress_rules", None) or []) + \
        list(getattr(record, "egress_rules", None) or [])
    for rule in current:
        wire = getattr(rule, "spec", None)
        direction = getattr(rule, "direction", None)
        if not isinstance(wire, dict) or direction is None:
            rtnval = False
            return rtnval
        have.append(rule_identity(wire=wire, direction=direction,
                                  compare_priority=False,
                                  compare_type=False))
    rtnval = (sorted(have) == wanted)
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

        The apply order is VPC → Subnet → Security Group (and its rules) →
        SSH keys → GPU Cluster → Instances (security groups on the network
        interface) → Disks → shared-filesystem attach.  Every stage reads
        existing run-id-labelled resources before creating so re-applies make
        no mutating calls.  Client calls receive the client aspects chosen by
        :func:`client_aspects`, never the ProvisioningAspects.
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

    def resolve_images(self, *, spec: NebiusSpec,
                       aspects: Any) -> Dict[str, Any]:
        """
            Resolve every instance's boot image before anything is created.

            Each neutral image is mapped to a Nebius public image family
            (:meth:`NebiusResolver.image_family_for`) and resolved with
            ``images.get_latest_by_family`` (``CloudImage.owner``, when it is
            a Nebius project id, names the project owning a private family).  A family that does
            not exist fails here, before any resource is made.

            :param spec: The NebiusSpec.
            :param aspects: Aspects.

            :returns: Instance name to its ``NebiusImage``.

            :raises: NebiusValidationError when an image's CPU architecture
                differs from the requested one.
        """
        rest_aspects = client_aspects(aspects=aspects)
        cache: Dict[Any, Any] = {}
        out: Dict[str, Any] = {}
        for inst in spec.instances:
            accelerated = len(inst.accelerators or []) > 0
            family = self._resolver.image_family_for(
                family=inst.image.family, version=inst.image.version,
                accelerated=accelerated)
            # CloudImage.owner is venue-specific (an AWS account on AWS);
            # only a Nebius project id names the project of a private family.
            owner = getattr(inst.image, "owner", None) or None
            if owner is not None and not str(owner).startswith("project-"):
                owner = None
            key = (family, owner)
            if key not in cache:
                cache[key] = self._client.images.get_latest_by_family(
                    family=family, project_id=owner, aspects=rest_aspects)
            image = cache[key]
            wanted_arch = self._resolver.cpu_architecture_of(
                architecture=inst.image.architecture)
            image_arch = getattr(image, "architecture", None)
            if wanted_arch is not None and image_arch is not None and \
                    str(image_arch).upper() != wanted_arch:
                err_msg_lines = ["The Nebius image does not match the "
                                 "instance's CPU architecture."]
                err_msg_lines.append("INSTANCE: {}".format(inst.name))
                err_msg_lines.append("FAMILY: {}".format(family))
                err_msg_lines.append("IMAGE: {}".format(image.id))
                err_msg_lines.append("WANTED: {}".format(wanted_arch))
                err_msg_lines.append("IMAGE ARCHITECTURE: {}".format(
                    image_arch))
                err_msg = os.linesep.join(err_msg_lines)
                raise NebiusValidationError(err_msg)
            out[inst.name] = image
        rtnval = out
        return rtnval

    def resolve_filesystems(self, *, spec: NebiusSpec,
                            aspects: Any) -> Dict[str, Any]:
        """
            Read every attach-only shared filesystem before anything is
            created, so a wrong ``existing_id`` fails without leaving
            resources behind.

            :param spec: The NebiusSpec.
            :param aspects: Aspects.

            :returns: Filesystem name to its ``NebiusFilesystem``.
        """
        rest_aspects = client_aspects(aspects=aspects)
        out: Dict[str, Any] = {}
        for sfs in spec.shared_filesystems:
            out[sfs.name] = self._client.filesystems.get(
                filesystem_id=sfs.existing_id, aspects=rest_aspects)
        rtnval = out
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

        rest_aspects = client_aspects(aspects=aspects)
        created: List[ProvisionedResource] = []
        skipped: List[str] = []

        # VPCs: an owned VPC (current or legacy name, matched by the run-id
        # label) is reused; a new one gets a run-scoped name.  vpcs.create is
        # idempotent by name, so what it returns must carry this run's label.
        # Nebius networks take their CIDR from a private pool the client
        # creates alongside (<name>-pool).
        vpc_ids: Dict[str, str] = {}
        existing_vpcs = self._client.vpcs.list(project_id=spec.parent_id,
                                               aspects=rest_aspects)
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
                                                aspects=rest_aspects),
                run_id=run_id, kind="vpc")
            vpc_ids[net.name] = vpc.id
            created.append(ProvisionedResource(
                kind="network", name=net.name, venue_id=vpc.id,
                attributes={"vpc_id": vpc.id, "cidr": net.cidr},
            ))

        # Subnets: zone_id is required by the client spec but not sent
        # (Nebius subnets have no zone).  Subnets and security groups get
        # run-scoped names: the client finds them by name per project.
        subnet_ids: Dict[str, str] = {}
        for subnet in spec.subnets:
            vpc_id = _resolve_reference(
                ids=vpc_ids, name=subnet.network, kind="network",
                referrer=subnet.name)
            existing_subnets = self._client.subnets.list(
                vpc_id=vpc_id, aspects=rest_aspects)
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
                vpc_id=vpc_id,
                name=run_resource_name(resource_name=subnet.name,
                                       run_id=run_id),
                ipv4_cidr_block=subnet.cidr, zone_id=subnet.zone,
                labels=labels,
            )
            created_subnet = require_run_owned(
                record=self._client.subnets.create(spec=subnet_spec,
                                                   aspects=rest_aspects),
                run_id=run_id, kind="subnet")
            subnet_ids[subnet.name] = created_subnet.id
            created.append(ProvisionedResource(
                kind="subnet", name=subnet.name,
                venue_id=created_subnet.id,
                attributes={"subnet_id": created_subnet.id,
                            "cidr": subnet.cidr},
            ))

        # Security groups.  Nebius rules are SecurityRule resources under the
        # group (nebius/vpc/v1/security_rule.proto); the client creates them
        # from the flat rule dicts.  A rule naming another group needs that
        # group's id, so such groups are created bare and their rules set
        # once every id is known.  An existing group's rules are read and
        # corrected only when they differ.
        sg_ids: Dict[str, str] = {}
        rules_settled: Dict[str, bool] = {}
        for sg in spec.security_groups:
            vpc_id = _resolve_reference(
                ids=vpc_ids, name=sg.network, kind="network",
                referrer=sg.name)
            existing_sgs = self._client.security_groups.list(
                vpc_id=vpc_id, aspects=rest_aspects)
            found = self._find_owned(records=existing_sgs, run_id=run_id,
                                     resource_name=sg.name)
            if found is not None:
                sg_ids[sg.name] = found.id
                rules_settled[sg.name] = False
                skipped.append(sg.name)
                continue
            labels = self._labels.base_labels(
                run_id=run_id, resource_name=sg.name,
                resource_kind="security_group", extra=dict(sg.tags),
            )
            ingress: Optional[List[Dict[str, Any]]] = None
            egress: Optional[List[Dict[str, Any]]] = None
            self_contained = len(sg_references(sg=sg)) == 0
            if self_contained:
                ingress, egress = translate_rules(sg=sg, sg_ids={})
            sg_spec = NebiusSecurityGroupSpec(
                vpc_id=vpc_id,
                name=run_resource_name(resource_name=sg.name, run_id=run_id),
                labels=labels,
                ingress_rules=ingress, egress_rules=egress,
            )
            created_sg = require_run_owned(
                record=self._client.security_groups.create(
                    spec=sg_spec, aspects=rest_aspects),
                run_id=run_id, kind="security_group")
            sg_ids[sg.name] = created_sg.id
            rules_settled[sg.name] = self_contained
            created.append(ProvisionedResource(
                kind="sg", name=sg.name, venue_id=created_sg.id,
                attributes={"sg_id": created_sg.id},
            ))

        for sg in spec.security_groups:
            for referenced in sg_references(sg=sg):
                _resolve_reference(ids=sg_ids, name=referenced,
                                   kind="security group", referrer=sg.name)
            if rules_settled[sg.name] is True:
                continue
            ingress, egress = translate_rules(sg=sg, sg_ids=sg_ids)
            current = self._client.security_groups.get(
                sg_id=sg_ids[sg.name], aspects=rest_aspects)
            if not _rules_match(record=current, ingress=ingress,
                                egress=egress):
                self._client.security_groups.set_rules(
                    sg_id=sg_ids[sg.name], ingress=ingress, egress=egress,
                    aspects=rest_aspects)

        # SSH keys: Nebius has no SSH-key resource.  The client keeps a
        # registry and writes a launched VM's keys into its cloud-init user
        # data (ssh_authorized_keys).  Keys are registered under run-scoped
        # names, so destroy removes only keys this run added.
        keypair_ids: Dict[str, str] = {}
        existing_keys = self._client.ssh_keys.list(aspects=rest_aspects)
        existing_key_names = set(key.name for key in existing_keys)
        for kp in spec.keypairs:
            key_name = run_key_name(keypair_name=kp.name, run_id=run_id)
            registered = self._client.ssh_keys.register(
                name=key_name, public_key=kp.public_key_material,
                aspects=rest_aspects,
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

    def _converge_security_groups(self, *, vm: Any, wanted: List[str],
                                  run_sg_ids: List[str],
                                  rest_aspects: Any) -> None:
        """
            Bring an existing VM's interface security groups to the declared
            set (MYT-227).

            With groups declared, the interface gets exactly those.  With none
            declared, only this run's groups are taken off (others, e.g. an
            operator's, stay); an empty list falls back to the network's
            default group (network_interface.proto).

            :param vm: The existing ``NebiusVm``.
            :param wanted: The declared group ids, in order.
            :param run_sg_ids: Every group id this run manages.
            :param rest_aspects: The client aspects.

            :returns: ``None``.
        """
        current = list(getattr(vm, "security_group_ids", None) or [])
        if len(wanted) > 0:
            target = list(wanted)
        else:
            target = [sg_id for sg_id in current if sg_id not in run_sg_ids]
        if sorted(current) == sorted(target):
            return
        handle = self._client.vms.set_security_groups(
            vm_id=vm.id, security_group_ids=target, aspects=rest_aspects)
        wait_for_task(handle=handle,
                      action="set security groups of VM {}".format(vm.id),
                      aspects=rest_aspects)
        return

    def apply_instances_and_disks(self, *, spec: NebiusSpec, run_id: str,
                                  network_state: Dict[str, Any],
                                  authkey_for: Any,
                                  aspects: Any,
                                  images: Optional[Dict[str, Any]] = None,
                                  filesystems: Optional[Dict[str, Any]] = None
                                  ) -> Dict[str, Any]:
        """
            Apply the GPU Cluster, disk and instance stages.

            Disks are created first so a new VM gets its disks and shared
            filesystems in the launch request (``NebiusVmSpec
            .secondary_disk_ids`` / ``filesystems``, attached READ_WRITE at
            creation): a new VM is never stopped to attach anything.  An
            existing VM that lacks one of its disks gets it with
            ``disks.attach`` (allowed on a running VM).

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param network_state: The dict returned by
                :meth:`apply_network_and_security`.
            :param authkey_for: Callable mapping an instance name to a VPN
                auth key (or ``None``).
            :param aspects: Aspects.
            :param images: The images from :meth:`resolve_images`; resolved
                here when ``None``.
            :param filesystems: The filesystems from
                :meth:`resolve_filesystems`; their ids default to the spec's
                ``existing_id`` when ``None``.

            :returns: A dict carrying ``created``, ``skipped``, the
                ``vpn_records`` list, the ``instance`` id map and the
                ``vm`` record map.
        """
        from ccai.restclient.nebius.specs.nebiusvmspec import NebiusVmSpec
        from ccai.restclient.nebius.specs.nebiusdiskspec import (
            NebiusDiskSpec
        )

        rest_aspects = client_aspects(aspects=aspects)
        created: List[ProvisionedResource] = []
        skipped: List[str] = []
        vpn_records: List[Dict[str, Any]] = []

        if images is None:
            images = self.resolve_images(spec=spec, aspects=aspects)
        mounts, _ = filesystem_mounts(spec=spec)

        gpu_group_ids = self._gpu_cluster.ensure_and_attach(
            spec=spec, run_id=run_id, aspects=aspects,
        )

        subnet_ids = network_state["subnet"]
        keypair_ids = network_state["keypair"]
        sg_ids = network_state.get("sg", {})
        run_sg_ids = list(sg_ids.values())

        # Every instance's references resolve before anything is created
        # (an unresolvable subnet must not leave orphan disks behind).
        for inst in spec.instances:
            _resolve_reference(ids=network_state["subnet"], name=inst.subnet,
                               kind="subnet", referrer=inst.name)
            for sg_name in inst.security_groups or []:
                _resolve_reference(ids=network_state.get("sg", {}),
                                   name=sg_name, kind="security group",
                                   referrer=inst.name)

        # Disks first: a new VM receives its disks at creation.
        instance_names = dict((inst.name, inst.name)
                              for inst in spec.instances)
        disks_for: Dict[str, List[str]] = {}
        existing_disks = self._client.disks.list(
            project_id=spec.parent_id, aspects=rest_aspects,
        ) if len(spec.volumes) > 0 else []
        for vol in spec.volumes:
            if vol.attached_to is not None:
                _resolve_reference(ids=instance_names, name=vol.attached_to,
                                   kind="instance", referrer=vol.name)
            found_disk = self._find_owned(records=existing_disks,
                                          run_id=run_id,
                                          resource_name=vol.name)
            if found_disk is not None:
                disk_id = found_disk.id
                skipped.append(vol.name)
            else:
                labels = self._labels.base_labels(
                    run_id=run_id, resource_name=vol.name,
                    resource_kind="disk", extra=dict(vol.tags),
                )
                disk_spec = NebiusDiskSpec(
                    parent_id=spec.parent_id, name=vol.name,
                    size_bytes=int(vol.size_gb) * _GIB,
                    type=map_storage_class(storage_class=vol.storage_class),
                    labels=labels,
                )
                disk, disk_handle = self._client.disks.create(
                    spec=disk_spec, aspects=rest_aspects)
                # The disk must be READY before it is attached.
                wait_for_task(handle=disk_handle,
                              action="create disk {}".format(vol.name),
                              aspects=rest_aspects)
                disk_id = disk.id
                created.append(ProvisionedResource(
                    kind="volume", name=vol.name, venue_id=disk.id,
                    attributes={"disk_id": disk.id, "size_gb": vol.size_gb,
                                "attached_to": vol.attached_to},
                ))
            if vol.attached_to is not None:
                disks_for.setdefault(vol.attached_to, []).append(disk_id)

        fs_ids: Dict[str, str] = {}
        for sfs in spec.shared_filesystems:
            record = (filesystems or {}).get(sfs.name, None)
            fs_ids[sfs.name] = record.id if record is not None \
                else sfs.existing_id

        existing_vms = self._client.vms.list(project_id=spec.parent_id,
                                             aspects=rest_aspects)
        instance_ids: Dict[str, str] = {}
        vm_records: Dict[str, Any] = {}
        launched: List[str] = []
        for inst in spec.instances:
            preset = self._resolver.size_to_preset(
                size_hint=inst.size, accelerators=inst.accelerators,
                interconnect=inst.interconnect,
            )
            subnet_id = _resolve_reference(
                ids=subnet_ids, name=inst.subnet, kind="subnet",
                referrer=inst.name)
            wanted_sgs = [
                _resolve_reference(ids=sg_ids, name=sg_name,
                                   kind="security group", referrer=inst.name)
                for sg_name in inst.security_groups or []]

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
                        vm_id=found_vm.id, aspects=rest_aspects)
                    wait_for_task(handle=terminate_handle,
                                  action="terminate VM {} for recreate".format(
                                      found_vm.id),
                                  aspects=rest_aspects)
                else:
                    # Idempotent re-apply: the VM already exists and has not
                    # drifted (or the change is not confirmed).  vms.launch has
                    # no server-side existence check, so relaunching would
                    # duplicate a billed VM.  Reuse the found instance and
                    # bring its interface security groups to the spec.
                    self._converge_security_groups(
                        vm=found_vm, wanted=wanted_sgs,
                        run_sg_ids=run_sg_ids, rest_aspects=rest_aspects)
                    # A disk the VM does not list (an earlier apply stopped
                    # between disk create and launch, or the disk was
                    # detached) is attached; Nebius allows that while running.
                    for disk_id in disks_for.get(inst.name, []):
                        self._attach_disk(disk_id=disk_id, vm=found_vm,
                                          instance_id=found_vm.id,
                                          volume=inst.name,
                                          rest_aspects=rest_aspects)
                    instance_ids[inst.name] = found_vm.id
                    vm_records[inst.name] = found_vm
                    skipped.append(inst.name)
                    continue

            platform = self._resolver.platform_for_preset(preset=preset)
            image = images[inst.name]

            ssh_key_ids: List[str] = []
            if inst.keypair is not None:
                ssh_key_ids.append(_resolve_reference(
                    ids=keypair_ids, name=inst.keypair, kind="key pair",
                    referrer=inst.name))

            # The client adds the SSH keys to the user data, which works only
            # on #cloud-config; a raw script is wrapped into cloud-config then.
            metadata: Dict[str, Any] = {}
            authkey = authkey_for(inst.name)
            user_data = self._user_data.render(
                instance=inst, authkey=authkey,
                mounts_fragment=mounts_cloud_init(
                    mounts=mounts.get(inst.name, [])),
                ensure_cloud_config=len(ssh_key_ids) > 0)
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
                preset=preset, subnet_id=subnet_id, image_id=image.id,
                region_id=spec.region_id, ssh_key_ids=ssh_key_ids,
                placement_group_id=placement_group_id, metadata=metadata,
                labels=labels,
                security_group_ids=wanted_sgs if len(wanted_sgs) > 0
                else None,
                public_ip=True if inst.public_ip is True else None,
                boot_disk_size_bytes=getattr(image, "min_disk_size_bytes",
                                             None),
                secondary_disk_ids=list(disks_for.get(inst.name, []))
                or None,
                filesystems=[{"filesystem_id": fs_ids[m["filesystem"]],
                              "mount_tag": m["tag"]}
                             for m in mounts.get(inst.name, [])] or None,
            )
            vm, handle = self._client.vms.launch(spec=vm_spec,
                                                 aspects=rest_aspects)
            wait_for_task(handle=handle,
                          action="launch VM {}".format(inst.name),
                          aspects=rest_aspects)
            instance_ids[inst.name] = vm.id
            vm_records[inst.name] = vm
            launched.append(inst.name)

            created.append(ProvisionedResource(
                kind="instance", name=inst.name, venue_id=vm.id,
                attributes={"vm_id": vm.id, "platform": platform,
                            "preset": preset, "image_id": image.id,
                            "security_group_ids": list(wanted_sgs),
                            "disk_ids": list(disks_for.get(inst.name, [])),
                            "filesystems": [m["filesystem"] for m in
                                            mounts.get(inst.name, [])],
                            "has_user_data": "user-data" in metadata},
            ))
            if inst.vpn_join is not None:
                vpn_records.append({
                    "instance_name": inst.name,
                    "instance_id": vm.id,
                    "vpn_provider": inst.vpn_join.provider,
                    "vpn_device_id": None,
                })

        rtnval = {
            "created": created,
            "skipped": skipped,
            "vpn_records": vpn_records,
            "instance": instance_ids,
            "vm": vm_records,
            "launched": launched,
        }
        return rtnval

    def _attach_disk(self, *, disk_id: str, vm: Optional[Any],
                     instance_id: Optional[str], volume: str,
                     rest_aspects: Any) -> None:
        """
            Attach a disk to its instance and wait for the instance update.

            :param disk_id: The Nebius disk id.
            :param vm: The instance record (its ``secondary_disk_ids`` tell
                whether the disk is attached already), or ``None``.
            :param instance_id: The instance id, or ``None`` (no attach).
            :param volume: The neutral volume name, for messages.
            :param rest_aspects: The client aspects.

            :returns: ``None``.
        """
        if instance_id is None:
            return
        attached = getattr(vm, "secondary_disk_ids", None) or []
        if disk_id in attached:
            return
        handle = self._client.disks.attach(disk_id=disk_id,
                                           instance_id=instance_id,
                                           aspects=rest_aspects)
        wait_for_task(handle=handle,
                      action="attach disk {} ({}) to VM {}".format(
                          volume, disk_id, instance_id),
                      aspects=rest_aspects)
        return

    def apply_storage_and_dns(self, *, spec: NebiusSpec, run_id: str,
                              compute_state: Dict[str, Any],
                              aspects: Any,
                              filesystems: Optional[Dict[str, Any]] = None
                              ) -> Dict[str, Any]:
        """
            Apply the shared-filesystem stage.

            Shared filesystems are attach-only in v1: an existing Nebius
            filesystem (``existing_id``) is given to the instances that mount
            it (see :func:`filesystem_mounts`) under a virtiofs mount tag
            derived from its name.  Nebius has no mount targets.  New VMs got
            their filesystems in the launch request; an existing VM that
            lacks one can get it only while stopped, so it is attached with
            ``vms.attach_filesystem(stop_if_running=True)`` (stop, attach,
            start) only when ``NebiusSpec.stop_vms_to_attach_filesystems`` is
            set; apply refuses earlier otherwise.  The instance's cloud-init
            carries the fstab entry that mounts it in the guest.  Object
            Storage is not exposed by the v1 Nebius interop client; buckets
            are rejected at validate-time.

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param compute_state: The dict returned by
                :meth:`apply_instances_and_disks`.
            :param aspects: Aspects.
            :param filesystems: The filesystems from
                :meth:`resolve_filesystems`; read here when ``None``.

            :returns: A dict carrying ``created`` and ``skipped``.

            :raises: NebiusValidationError when an existing VM lacks a
                filesystem and the restart was not opted in to.
        """
        rest_aspects = client_aspects(aspects=aspects)
        created: List[ProvisionedResource] = []
        skipped: List[str] = []

        instance_ids: Dict[str, str] = compute_state.get("instance", {})
        vm_records: Dict[str, Any] = compute_state.get("vm", {})
        launched = set(compute_state.get("launched", []))
        mounts, _ = filesystem_mounts(spec=spec)
        if filesystems is None:
            filesystems = self.resolve_filesystems(spec=spec, aspects=aspects)
        allow_stop = getattr(spec, "stop_vms_to_attach_filesystems",
                             False) is True

        attached_to: Dict[str, List[str]] = {}
        for inst in spec.instances:
            vm_id = instance_ids.get(inst.name, None)
            if vm_id is None:
                continue
            wanted = [dict(m, filesystem_id=filesystems[m["filesystem"]].id)
                      for m in mounts.get(inst.name, [])]
            for mount in wanted:
                attached_to.setdefault(mount["filesystem"], []).append(
                    inst.name)
            if inst.name in launched:
                continue
            missing = missing_filesystems(vm=vm_records.get(inst.name, None),
                                          mounts=wanted)
            if len(missing) == 0:
                continue
            if allow_stop is not True:
                err_msg_lines = ["An existing Nebius VM lacks shared "
                                 "filesystems; attaching them restarts it."]
                err_msg_lines.append("INSTANCE: {}".format(inst.name))
                err_msg_lines.append("FILESYSTEMS: {}".format(
                    ", ".join(m["filesystem"] for m in missing)))
                err_msg_lines.append("Set NebiusSpec.stop_vms_to_attach_"
                                     "filesystems=True to allow the restart.")
                err_msg = os.linesep.join(err_msg_lines)
                raise NebiusValidationError(err_msg)
            for mount in missing:
                wait_for_task(
                    handle=self._client.vms.attach_filesystem(
                        vm_id=vm_id, filesystem_id=mount["filesystem_id"],
                        mount_tag=mount["tag"], stop_if_running=True,
                        aspects=rest_aspects),
                    action="attach filesystem {} to VM {} (stop/start)".format(
                        mount["filesystem_id"], vm_id),
                    aspects=rest_aspects)

        for sfs in spec.shared_filesystems:
            existing_fs = filesystems[sfs.name]
            created.append(ProvisionedResource(
                kind="shared_filesystem", name=sfs.name,
                venue_id=existing_fs.id,
                attributes={"filesystem_id": existing_fs.id,
                            "attach_only": True,
                            "attached_to": attached_to.get(sfs.name, [])},
            ))

        rtnval = {"created": created, "skipped": skipped}
        return rtnval
