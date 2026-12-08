"""
    .. module:: _mockclient
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: In-memory stateful mock of the Nebius interop client used by
        the Nebius venue tests.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The mock mirrors the api groups of codecraftai-restclient-nebius 2.0
    (the client corrected to the public Nebius API, github.com/nebius/api):
    method names and signatures match, and so do the behaviours the venue
    depends on:

    - ``security_groups.list`` returns groups without their rules; ``get``
      reads the rules as ``NebiusSecurityRule`` models; rules are separate
      resources created from flat rule dicts with the client's own
      ``wanted_rules`` conversion, and ``set_rules`` is a create-then-delete
      diff;
    - ``ssh_keys`` is a registry; ``vms.launch`` writes the registered keys
      into the cloud-init user data (and refuses what the client refuses);
    - ``vms.launch`` attaches ``secondary_disk_ids`` and ``filesystems`` at
      creation; ``vms.attach_filesystem`` needs a stopped instance unless
      ``stop_if_running=True`` (then it stops, attaches and starts), and
      otherwise raises ``NebiusApiError`` code 9 (FAILED_PRECONDITION);
      ``read_only=True`` is refused;
    - ``mount_targets`` raises ``NotImplementedError``;
    - ``images`` resolves families to images carrying a minimum disk size.

    Conditions for which the real client raises ``SemanticError`` raise
    ``MockClientRefusal`` here, so a venue bug fails one test instead of
    halting the whole run.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re

from typing import Any, Dict, List, Optional, Tuple

from ccai.restclient.nebius.model.nebiusvpc import NebiusVpc
from ccai.restclient.nebius.model.nebiussubnet import NebiusSubnet
from ccai.restclient.nebius.model.nebiussecuritygroup import (
    NebiusSecurityGroup
)
from ccai.restclient.nebius.model.nebiussecurityrule import (
    NebiusSecurityRule
)
from ccai.restclient.nebius.model.nebiussshkey import NebiusSshKey
from ccai.restclient.nebius.model.nebiusdisk import NebiusDisk
from ccai.restclient.nebius.model.nebiusimage import NebiusImage
from ccai.restclient.nebius.model.nebiusplacementgroup import (
    NebiusPlacementGroup
)
from ccai.restclient.nebius.model.nebiusvm import NebiusVm
from ccai.restclient.nebius.model.nebiusfilesystem import NebiusFilesystem
from ccai.restclient.nebius.model.nebiusoperationresult import (
    NebiusOperationResult
)
from ccai.restclient.nebius.model.nebiustaskhandle import NebiusTaskHandle


MOCK_IMAGE_MIN_DISK_BYTES = 20 * 1024 ** 3

_TOP_LEVEL_SSH_KEYS = re.compile(r"^ssh_authorized_keys\s*:", re.MULTILINE)


class MockClientRefusal(AssertionError):
    """
        Raised where the real client would raise ``SemanticError``.
    """


def _done_handle(*, operation_id: str, client: Any) -> NebiusTaskHandle:
    """
        Build a task handle whose operation already finished (DONE), so
        ``wait()`` returns a SUCCEEDED TaskResult without polling.

        :param operation_id: The operation / resource id.
        :param client: The owning mock group.

        :returns: The completed handle.
    """
    rtnval = NebiusTaskHandle(
        operation_id=operation_id, client=client,
        result=NebiusOperationResult(id=operation_id, done=True,
                                     status="DONE",
                                     resource_id=operation_id),
        resource_id=operation_id)
    return rtnval


class _State:
    """
        Shared mutable store backing every mock api group.
    """

    def __init__(self) -> None:
        """
            Construct an empty _State.
        """
        self.counter: int = 0
        self.vpcs: List[NebiusVpc] = []
        self.subnets: List[NebiusSubnet] = []
        self.security_groups: List[NebiusSecurityGroup] = []
        self.security_rules: List[NebiusSecurityRule] = []
        self.ssh_keys: List[NebiusSshKey] = []
        self.disks: List[NebiusDisk] = []
        self.placement_groups: List[NebiusPlacementGroup] = []
        self.vms: List[NebiusVm] = []
        self.filesystems: List[NebiusFilesystem] = []
        self.images: List[NebiusImage] = []
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        return

    def next_id(self, *, prefix: str) -> str:
        """
            Return the next monotonic identifier for a prefix.

            :param prefix: The identifier prefix.

            :returns: A unique identifier string.
        """
        self.counter = self.counter + 1
        rtnval = "{}-{}".format(prefix, self.counter)
        return rtnval

    def record(self, name: str, **kwargs: Any) -> None:
        """
            Record a mutating call (name and arguments) for assertions.

            :param name: ``group.method``.
            :param kwargs: The call's arguments.
        """
        self.calls.append((name, dict(kwargs)))
        return

    def vm(self, vm_id: str) -> NebiusVm:
        """
            Return a VM by id.

            :param vm_id: The VM id.

            :returns: The record.

            :raises: KeyError when unknown.
        """
        for record in self.vms:
            if record.id == vm_id:
                return record
        raise KeyError(vm_id)


class _VpcsGroup:
    """
        Mock VPCs (networks) api group.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, project_id: str, aspects: Any = None
             ) -> List[NebiusVpc]:
        rtnval = [v for v in self._state.vpcs if v.parent_id == project_id]
        return rtnval

    def get(self, *, vpc_id: str, aspects: Any = None) -> NebiusVpc:
        for record in self._state.vpcs:
            if record.id == vpc_id:
                return record
        raise KeyError(vpc_id)

    def find_by_name(self, *, project_id: str, name: str,
                     aspects: Any = None) -> Optional[NebiusVpc]:
        for record in self._state.vpcs:
            if record.parent_id == project_id and record.name == name:
                return record
        return None

    def create(self, *, spec: Any, aspects: Any = None) -> NebiusVpc:
        """
            Idempotently create a network (and its pool) by name.
        """
        existing = self.find_by_name(project_id=spec.parent_id,
                                     name=spec.name)
        if existing is not None:
            return existing
        self._state.record("vpcs.create", spec=spec)
        record = NebiusVpc(id=self._state.next_id(prefix="vpcnetwork"),
                           name=spec.name, parent_id=spec.parent_id,
                           ipv4_cidr_block=spec.ipv4_cidr_block,
                           ipv4_cidr_blocks=[spec.ipv4_cidr_block],
                           status="READY", labels=spec.labels)
        self._state.vpcs.append(record)
        return record

    def delete(self, *, vpc_id: str, aspects: Any = None) -> None:
        self._state.record("vpcs.delete", vpc_id=vpc_id)
        self._state.vpcs = [v for v in self._state.vpcs if v.id != vpc_id]
        return


def _refuse_name_clash(*, records: List[Any], name: str, vpc_id: str,
                       kind: str) -> None:
    """
        Names are unique per project: a same-named object in another network
        is a 409 conflict, as in the client.
    """
    from ccai.restclient.nebius.exceptions.nebiusexceptions import (
        NebiusApiError
    )

    for record in records:
        if record.name == name and record.vpc_id != vpc_id:
            raise NebiusApiError(
                "Nebius {} {!r} exists in another network.".format(kind, name),
                status=409, code=6)
    return


class _SubnetsGroup:
    """
        Mock subnets api group.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, vpc_id: str, aspects: Any = None
             ) -> List[NebiusSubnet]:
        rtnval = [s for s in self._state.subnets if s.vpc_id == vpc_id]
        return rtnval

    def find_by_name(self, *, vpc_id: str, name: str,
                     aspects: Any = None) -> Optional[NebiusSubnet]:
        for record in self._state.subnets:
            if record.vpc_id == vpc_id and record.name == name:
                return record
        return None

    def create(self, *, spec: Any, aspects: Any = None) -> NebiusSubnet:
        """
            Idempotently create a subnet by name (zone_id is not sent).
        """
        existing = self.find_by_name(vpc_id=spec.vpc_id, name=spec.name)
        if existing is not None:
            return existing
        _refuse_name_clash(records=self._state.subnets, name=spec.name,
                           vpc_id=spec.vpc_id, kind="subnet")
        self._state.record("subnets.create", spec=spec)
        record = NebiusSubnet(id=self._state.next_id(prefix="vpcsubnet"),
                              name=spec.name, vpc_id=spec.vpc_id,
                              ipv4_cidr_block=spec.ipv4_cidr_block,
                              status="READY", labels=spec.labels)
        self._state.subnets.append(record)
        return record

    def delete(self, *, subnet_id: str, aspects: Any = None) -> None:
        self._state.record("subnets.delete", subnet_id=subnet_id)
        self._state.subnets = [s for s in self._state.subnets
                               if s.id != subnet_id]
        return


def _wanted(*, ingress: Any, egress: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """
        Convert flat rule dicts the way the client does, refusing what the
        client refuses.

        :param ingress: Ingress entries, or ``None``.
        :param egress: Egress entries, or ``None``.

        :returns: ``(direction, spec JSON)`` pairs.

        :raises: MockClientRefusal for rules the client rejects.
    """
    from ccai.restclient.nebius.specs.nebiussecurityrulespec import (
        SECURITY_RULE_MAX_CIDRS, SECURITY_RULE_MAX_PORTS, wanted_rules
    )

    for entries, cidr_key in ((ingress, "source_cidrs"),
                              (egress, "destination_cidrs")):
        for entry in entries or []:
            low = entry.get("from_port", None)
            high = entry.get("to_port", None)
            if low is not None and high is not None:
                all_ports = (low == 0 and high == 0) or \
                    (low <= 1 and high == 65535)
                if low < 0 or high > 65535 or low > high or \
                        (not all_ports and
                         high - max(low, 1) + 1 > SECURITY_RULE_MAX_PORTS):
                    raise MockClientRefusal(
                        "client would raise SemanticError for port range "
                        "{}..{}".format(low, high))
            if len(entry.get(cidr_key, None) or []) > \
                    SECURITY_RULE_MAX_CIDRS:
                raise MockClientRefusal(
                    "client would raise SemanticError for too many CIDRs")
            if entry.get("protocol", None) not in ("ANY", "TCP", "UDP",
                                                   "ICMP"):
                raise MockClientRefusal(
                    "client would raise SemanticError for protocol "
                    "{!r}".format(entry.get("protocol", None)))
    rtnval = wanted_rules(ingress=ingress, egress=egress)
    return rtnval


class _SecurityGroupsGroup:
    """
        Mock security-groups api group (groups plus SecurityRule resources).
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, vpc_id: str, aspects: Any = None
             ) -> List[NebiusSecurityGroup]:
        """
            List the groups of a network; rule lists are not read (None),
            as with ``GET /vpc/v1/security-groups/list-by-network``.
        """
        rtnval = [NebiusSecurityGroup(id=g.id, name=g.name, vpc_id=g.vpc_id,
                                      labels=g.labels, parent_id=g.parent_id)
                  for g in self._state.security_groups
                  if g.vpc_id == vpc_id]
        return rtnval

    def find_by_name(self, *, vpc_id: str, name: str,
                     aspects: Any = None) -> Optional[NebiusSecurityGroup]:
        for record in self.list(vpc_id=vpc_id):
            if record.name == name:
                return record
        return None

    def list_rules(self, *, sg_id: str, aspects: Any = None
                   ) -> List[NebiusSecurityRule]:
        rtnval = [r for r in self._state.security_rules
                  if r.security_group_id == sg_id]
        return rtnval

    def get(self, *, sg_id: str, aspects: Any = None) -> NebiusSecurityGroup:
        """
            Read a group with its rules split by direction.
        """
        for group in self._state.security_groups:
            if group.id == sg_id:
                rules = self.list_rules(sg_id=sg_id)
                rtnval = NebiusSecurityGroup(
                    id=group.id, name=group.name, vpc_id=group.vpc_id,
                    labels=group.labels, parent_id=group.parent_id,
                    ingress_rules=[r for r in rules
                                   if r.direction == "INGRESS"],
                    egress_rules=[r for r in rules
                                  if r.direction == "EGRESS"])
                return rtnval
        raise KeyError(sg_id)

    def _create_rule(self, *, sg_id: str, direction: str,
                     wire: Dict[str, Any]) -> None:
        rule_id = self._state.next_id(prefix="vpcsecurityrule")
        self._state.record("security_groups.create_rule", sg_id=sg_id,
                           direction=direction, wire=wire)
        self._state.security_rules.append(NebiusSecurityRule.from_resource({
            "metadata": {"id": rule_id, "parentId": sg_id,
                         "name": "{}-{}".format(direction.lower(), rule_id)},
            "spec": wire,
        }))
        return

    def create(self, *, spec: Any, aspects: Any = None
               ) -> NebiusSecurityGroup:
        """
            Idempotently create a group by name, then its rules.
        """
        wanted = _wanted(ingress=spec.ingress_rules, egress=spec.egress_rules)
        existing = self.find_by_name(vpc_id=spec.vpc_id, name=spec.name)
        if existing is not None:
            rtnval = self.get(sg_id=existing.id)
            return rtnval
        _refuse_name_clash(records=self._state.security_groups,
                           name=spec.name, vpc_id=spec.vpc_id,
                           kind="security group")
        self._state.record("security_groups.create", spec=spec)
        group = NebiusSecurityGroup(
            id=self._state.next_id(prefix="vpcsecuritygroup"),
            name=spec.name, vpc_id=spec.vpc_id, labels=spec.labels)
        self._state.security_groups.append(group)
        for direction, wire in wanted:
            self._create_rule(sg_id=group.id, direction=direction, wire=wire)
        rtnval = self.get(sg_id=group.id)
        return rtnval

    def set_rules(self, *, sg_id: str, ingress: Any = None, egress: Any = None,
                  aspects: Any = None) -> NebiusSecurityGroup:
        """
            Create the missing rules, then delete the unwanted ones.
        """
        from ccai.restclient.nebius.specs.nebiussecurityrulespec import (
            rule_identity
        )

        self._state.record("security_groups.set_rules", sg_id=sg_id,
                           ingress=ingress, egress=egress)
        wanted = _wanted(ingress=ingress or [], egress=egress or [])
        unmatched = list(self.list_rules(sg_id=sg_id))
        to_create = []
        for direction, wire in wanted:
            key = rule_identity(wire=wire, direction=direction,
                                compare_priority=False, compare_type=False)
            match = None
            for index, rule in enumerate(unmatched):
                if rule.direction == direction and rule_identity(
                        wire=rule.spec, direction=direction,
                        compare_priority=False, compare_type=False) == key:
                    match = index
                    break
            if match is None:
                to_create.append((direction, wire))
            else:
                unmatched.pop(match)
        for direction, wire in to_create:
            self._create_rule(sg_id=sg_id, direction=direction, wire=wire)
        gone = set(rule.id for rule in unmatched)
        self._state.security_rules = [r for r in self._state.security_rules
                                      if r.id not in gone]
        rtnval = self.get(sg_id=sg_id)
        return rtnval

    def delete(self, *, sg_id: str, aspects: Any = None) -> None:
        """
            Delete a group's rules, then the group; unknown ids are a no-op.
        """
        self._state.record("security_groups.delete", sg_id=sg_id)
        self._state.security_rules = [
            r for r in self._state.security_rules
            if r.security_group_id != sg_id]
        self._state.security_groups = [
            g for g in self._state.security_groups if g.id != sg_id
        ]
        return


class _SshKeysGroup:
    """
        Mock SSH-key registry (Nebius has no SSH-key resource).
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, aspects: Any = None) -> List[NebiusSshKey]:
        rtnval = list(self._state.ssh_keys)
        return rtnval

    def find_by_name(self, *, name: str, aspects: Any = None
                     ) -> Optional[NebiusSshKey]:
        for key in self._state.ssh_keys:
            if key.name == name:
                return key
        return None

    def get(self, *, key_id: str) -> Optional[NebiusSshKey]:
        for key in self._state.ssh_keys:
            if key.id == key_id:
                return key
        return None

    def register(self, *, name: str, public_key: str, aspects: Any = None
                 ) -> NebiusSshKey:
        existing = self.find_by_name(name=name)
        if existing is not None:
            return existing
        record = NebiusSshKey(id=self._state.next_id(prefix="local-sshkey"),
                              name=name, public_key=public_key.strip(),
                              fingerprint="fp-{}".format(name))
        self._state.ssh_keys.append(record)
        return record

    def delete(self, *, key_id: str, aspects: Any = None) -> None:
        self._state.ssh_keys = [k for k in self._state.ssh_keys
                                if k.id != key_id]
        return


class _DisksGroup:
    """
        Mock disks api group.
    """

    def __init__(self, *, state: _State, vms: "_VmsGroup") -> None:
        self._state = state
        self._vms = vms
        return

    def list(self, *, project_id: str, aspects: Any = None
             ) -> List[NebiusDisk]:
        rtnval = [d for d in self._state.disks
                  if d.parent_id == project_id]
        return rtnval

    def create(self, *, spec: Any, aspects: Any = None
               ) -> Tuple[NebiusDisk, NebiusTaskHandle]:
        """
            Create a disk.  Not idempotent by name (as the client); the
            venue checks for an existing disk first.
        """
        from ccai.restclient.nebius.apigroups.disksgroup import DISK_TYPES

        disk_type = str(spec.type).strip().upper().replace("-", "_")
        if disk_type not in DISK_TYPES:
            raise MockClientRefusal("unknown disk type {!r}".format(spec.type))
        self._state.record("disks.create", spec=spec)
        record = NebiusDisk(id=self._state.next_id(prefix="computedisk"),
                            name=spec.name, parent_id=spec.parent_id,
                            size_bytes=spec.size_bytes, type=disk_type,
                            status="READY", labels=spec.labels)
        self._state.disks.append(record)
        handle = _done_handle(operation_id=record.id, client=self)
        return (record, handle)

    def attach(self, *, disk_id: str, instance_id: str, aspects: Any = None
               ) -> NebiusTaskHandle:
        """
            Attach a disk (delegates to the instance update, as the client).
        """
        rtnval = self._vms.attach_disk(vm_id=instance_id, disk_id=disk_id)
        return rtnval

    def delete(self, *, disk_id: str, aspects: Any = None) -> None:
        self._state.record("disks.delete", disk_id=disk_id)
        self._state.disks = [d for d in self._state.disks
                             if d.id != disk_id]
        return


class _PlacementGroupsGroup:
    """
        Mock placement-groups (GPU clusters) api group.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, project_id: str, aspects: Any = None
             ) -> List[NebiusPlacementGroup]:
        rtnval = [p for p in self._state.placement_groups
                  if p.parent_id == project_id]
        return rtnval

    def find_by_name(self, *, project_id: str, name: str,
                     aspects: Any = None) -> Optional[NebiusPlacementGroup]:
        for record in self._state.placement_groups:
            if record.parent_id == project_id and record.name == name:
                return record
        return None

    def create(self, *, spec: Any, aspects: Any = None
               ) -> NebiusPlacementGroup:
        existing = self.find_by_name(project_id=spec.parent_id,
                                     name=spec.name)
        if existing is not None:
            return existing
        self._state.record("placement_groups.create", spec=spec)
        record = NebiusPlacementGroup(
            id=self._state.next_id(prefix="computegpucluster"),
            name=spec.name, parent_id=spec.parent_id,
            interconnect=spec.infiniband_fabric or spec.interconnect,
            infiniband_fabric=spec.infiniband_fabric,
            status="READY", labels=spec.labels,
        )
        self._state.placement_groups.append(record)
        return record

    def delete(self, *, placement_group_id: str, aspects: Any = None
               ) -> None:
        self._state.placement_groups = [
            p for p in self._state.placement_groups
            if p.id != placement_group_id
        ]
        return


class _VmsGroup:
    """
        Mock vms (instances) api group.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        self.client: Any = None
        return

    def list(self, *, project_id: str, aspects: Any = None
             ) -> List[NebiusVm]:
        rtnval = [v for v in self._state.vms
                  if v.parent_id == project_id]
        return rtnval

    def get(self, *, vm_id: str, aspects: Any = None) -> NebiusVm:
        rtnval = self._state.vm(vm_id)
        return rtnval

    def available_platforms(self, *, project_id: Optional[str] = None,
                            region_id: Optional[str] = None,
                            aspects: Any = None) -> List[str]:
        if project_id is None or len(project_id) == 0:
            raise MockClientRefusal("available_platforms needs project_id")
        rtnval = ["cpu-d3", "cpu-e2", "gpu-h100-sxm", "gpu-h200-sxm"]
        return rtnval

    def _user_data(self, *, spec: Any) -> Optional[str]:
        """
            Build the launch user data as the client does
            (``vmsgroup.render_user_data``), refusing what it refuses.
        """
        from ccai.restclient.nebius.apigroups.vmsgroup import render_user_data

        metadata = spec.metadata or {}
        unknown = [key for key in metadata if key not in ("user-data",
                                                          "user_data")]
        if len(unknown) > 0:
            raise MockClientRefusal("unknown metadata keys {}".format(unknown))
        user_data = spec.cloud_init_user_data
        for key in ("user-data", "user_data"):
            if key in metadata:
                if user_data is not None:
                    raise MockClientRefusal("user data given twice")
                user_data = metadata[key]

        keys: List[str] = []
        for key_id in spec.ssh_key_ids or []:
            key = self.client.ssh_keys.get(key_id=key_id)
            if key is None:
                raise MockClientRefusal("unregistered ssh key {}".format(
                    key_id))
            keys.append(key.public_key)
        if len(keys) > 0 and user_data is not None and \
                len(user_data.strip()) > 0:
            first = user_data.lstrip().split("\n", 1)[0].strip()
            if first != "#cloud-config":
                raise MockClientRefusal(
                    "SSH keys with non-cloud-config user data")
            if _TOP_LEVEL_SSH_KEYS.search(user_data) is not None:
                raise MockClientRefusal(
                    "cloud-config already sets ssh_authorized_keys")
        rtnval = render_user_data(user_data=user_data, public_keys=keys)
        return rtnval

    def launch(self, *, spec: Any, aspects: Any = None
               ) -> Tuple[NebiusVm, NebiusTaskHandle]:
        """
            Launch a VM.  Not idempotent by name (as the client); the venue
            checks for an existing VM first.
        """
        if spec.boot_disk_size_bytes is None:
            image = self.client.images.get(image_id=spec.image_id)
            if image.min_disk_size_bytes is None:
                raise MockClientRefusal("no boot disk size")
        user_data = self._user_data(spec=spec)
        known_disks = set(d.id for d in self._state.disks)
        for disk_id in spec.secondary_disk_ids or []:
            if disk_id not in known_disks:
                raise RuntimeError("mock: unknown disk {}".format(disk_id))
        fs_ids: List[str] = []
        for entry in spec.filesystems or []:
            tag = entry.get("mount_tag", None)
            if set(entry.keys()) != {"filesystem_id", "mount_tag"} or \
                    not isinstance(tag, str) or not 0 < len(tag) <= 37:
                raise MockClientRefusal("bad filesystems entry {!r}".format(
                    entry))
            fs_ids.append(entry["filesystem_id"])
        self._state.record("vms.launch", spec=spec)
        metadata = {"user-data": user_data} if user_data is not None else {}
        record = NebiusVm(
            id=self._state.next_id(prefix="computeinstance"), name=spec.name,
            parent_id=spec.parent_id, platform=spec.platform,
            preset=spec.preset, subnet_id=spec.subnet_id, status="RUNNING",
            placement_group_id=spec.placement_group_id,
            metadata=metadata, labels=spec.labels,
            security_group_ids=list(spec.security_group_ids or []),
            public_ip="203.0.113.10" if spec.public_ip else None,
            secondary_disk_ids=list(spec.secondary_disk_ids or []),
            filesystem_ids=fs_ids,
        )
        self._state.vms.append(record)
        for disk in self._state.disks:
            if disk.id in record.secondary_disk_ids:
                disk.attached_to = record.id
        handle = _done_handle(operation_id=record.id, client=self)
        return (record, handle)

    def set_security_groups(self, *, vm_id: str,
                            security_group_ids: List[str],
                            aspects: Any = None) -> NebiusTaskHandle:
        record = self._state.vm(vm_id)
        self._state.record("vms.set_security_groups", vm_id=vm_id,
                           security_group_ids=list(security_group_ids))
        record.security_group_ids = list(security_group_ids)
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval

    def attach_disk(self, *, vm_id: str, disk_id: str,
                    read_only: bool = False,
                    aspects: Any = None) -> NebiusTaskHandle:
        record = self._state.vm(vm_id)
        if disk_id not in (record.secondary_disk_ids or []):
            self._state.record("vms.attach_disk", vm_id=vm_id,
                               disk_id=disk_id)
            record.secondary_disk_ids = list(record.secondary_disk_ids
                                             or []) + [disk_id]
            for disk in self._state.disks:
                if disk.id == disk_id:
                    disk.attached_to = vm_id
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval

    def attach_filesystem(self, *, vm_id: str, filesystem_id: str,
                          mount_tag: str, read_only: bool = False,
                          stop_if_running: bool = False,
                          aspects: Any = None) -> NebiusTaskHandle:
        """
            Attach a filesystem; the VM must be STOPPED unless
            stop_if_running (then stop, attach, start), as in the client.
        """
        from ccai.restclient.nebius.exceptions.nebiusexceptions import (
            NebiusApiError
        )

        if read_only is True:
            raise MockClientRefusal("read_only attachments are refused")
        if mount_tag is None or not 0 < len(mount_tag) <= 37:
            raise MockClientRefusal("bad mount tag {!r}".format(mount_tag))
        record = self._state.vm(vm_id)
        if filesystem_id in (record.filesystem_ids or []):
            rtnval = _done_handle(operation_id=vm_id, client=self)
            return rtnval
        restart = False
        if record.status != "STOPPED":
            if stop_if_running is not True or record.status != "RUNNING":
                raise NebiusApiError(
                    "Nebius instance {!r} must be STOPPED to attach a "
                    "filesystem (state {}).".format(vm_id, record.status),
                    status=400, code=9)
            restart = True
            self.power_off(vm_id=vm_id)
        self._state.record("vms.attach_filesystem", vm_id=vm_id,
                           filesystem_id=filesystem_id, mount_tag=mount_tag,
                           stop_if_running=stop_if_running)
        record.filesystem_ids = list(record.filesystem_ids or []) + \
            [filesystem_id]
        if restart:
            self.power_on(vm_id=vm_id)
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval

    def power_off(self, *, vm_id: str, aspects: Any = None
                  ) -> NebiusTaskHandle:
        self._state.record("vms.power_off", vm_id=vm_id)
        self._state.vm(vm_id).status = "STOPPED"
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval

    def power_on(self, *, vm_id: str, aspects: Any = None
                 ) -> NebiusTaskHandle:
        self._state.record("vms.power_on", vm_id=vm_id)
        self._state.vm(vm_id).status = "RUNNING"
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval

    def terminate(self, *, vm_id: str, aspects: Any = None
                  ) -> Optional[NebiusTaskHandle]:
        """
            Terminate a VM (idempotent on a missing id).
        """
        present = any(v.id == vm_id for v in self._state.vms)
        self._state.vms = [v for v in self._state.vms if v.id != vm_id]
        if present is False:
            rtnval: Optional[NebiusTaskHandle] = None
            return rtnval
        self._state.record("vms.terminate", vm_id=vm_id)
        rtnval = _done_handle(operation_id=vm_id, client=self)
        return rtnval


class _FilesystemsGroup:
    """
        Mock filesystems api group.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def get(self, *, filesystem_id: str, aspects: Any = None
            ) -> NebiusFilesystem:
        """
            Fetch a shared filesystem by identifier (created on first access,
            standing in for a filesystem that already exists).
        """
        for fs in self._state.filesystems:
            if fs.id == filesystem_id:
                return fs
        record = NebiusFilesystem(id=filesystem_id, name=filesystem_id,
                                  status="READY")
        self._state.filesystems.append(record)
        return record


class _MountTargetsGroup:
    """
        Mock mount-targets api group: Nebius has none, as in the client.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, filesystem_id: str, aspects: Any = None) -> Any:
        raise NotImplementedError("Nebius has no mount targets; use "
                                  "vms.attach_filesystem.")

    def create(self, *, spec: Any, aspects: Any = None) -> Any:
        raise NotImplementedError("Nebius has no mount targets; use "
                                  "vms.attach_filesystem.")

    def delete(self, *, mount_target_id: str, aspects: Any = None) -> Any:
        raise NotImplementedError("Nebius has no mount targets; use "
                                  "vms.attach_filesystem.")


class _ImagesGroup:
    """
        Mock images api group: every family resolves to one AMD64 image.
    """

    def __init__(self, *, state: _State) -> None:
        self._state = state
        return

    def list(self, *, region: Optional[str] = None,
             project_id: Optional[str] = None,
             aspects: Any = None) -> List[NebiusImage]:
        if (region is None) == (project_id is None):
            raise MockClientRefusal("images.list needs exactly one of "
                                    "region / project_id")
        rtnval = list(self._state.images)
        return rtnval

    def get(self, *, image_id: str, aspects: Any = None) -> NebiusImage:
        for image in self._state.images:
            if image.id == image_id:
                return image
        raise KeyError(image_id)

    def get_latest_by_family(self, *, family: str,
                             project_id: Optional[str] = None,
                             aspects: Any = None) -> NebiusImage:
        self._state.record("images.get_latest_by_family", family=family,
                           project_id=project_id)
        for image in self._state.images:
            if image.family == family and image.parent_id == project_id:
                return image
        image = NebiusImage(
            id=self._state.next_id(prefix="computeimage"),
            name=family, family=family, architecture="AMD64",
            status="READY", parent_id=project_id,
            min_disk_size_bytes=MOCK_IMAGE_MIN_DISK_BYTES)
        self._state.images.append(image)
        return image


class MockNebiusClient:
    """
        In-memory stateful mock of the Nebius interop client.

        Mirrors the api-group surface (``vpcs``, ``subnets``,
        ``security_groups``, ``ssh_keys``, ``disks``, ``placement_groups``,
        ``vms``, ``filesystems``, ``mount_targets``, ``images``) of
        codecraftai-restclient-nebius 2.0 used by the
        :class:`NebiusCloudProvisioner`.  State persists across calls so
        idempotent-apply and destroy semantics can be exercised.
    """

    def __init__(self) -> None:
        """
            Construct an empty MockNebiusClient.
        """
        self._state: _State = _State()
        self.vpcs: _VpcsGroup = _VpcsGroup(state=self._state)
        self.subnets: _SubnetsGroup = _SubnetsGroup(state=self._state)
        self.security_groups: _SecurityGroupsGroup = _SecurityGroupsGroup(
            state=self._state,
        )
        self.ssh_keys: _SshKeysGroup = _SshKeysGroup(state=self._state)
        self.vms: _VmsGroup = _VmsGroup(state=self._state)
        self.vms.client = self
        self.disks: _DisksGroup = _DisksGroup(state=self._state,
                                              vms=self.vms)
        self.placement_groups: _PlacementGroupsGroup = _PlacementGroupsGroup(
            state=self._state,
        )
        self.filesystems: _FilesystemsGroup = _FilesystemsGroup(
            state=self._state,
        )
        self.mount_targets: _MountTargetsGroup = _MountTargetsGroup(
            state=self._state,
        )
        self.images: _ImagesGroup = _ImagesGroup(state=self._state)
        return

    @property
    def state(self) -> _State:
        """
            The shared mutable store backing the mock.

            :returns: The :class:`_State` instance.
        """
        rtnval = self._state
        return rtnval
