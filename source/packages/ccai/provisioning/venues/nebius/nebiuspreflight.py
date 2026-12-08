"""
    .. module:: nebiuspreflight
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Static checks of a NebiusSpec against what the public Nebius
        API can express, and the shared-filesystem attachment plan.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The checks here need no remote call.  ``validate`` reports them, and
    ``apply`` runs them before it creates anything, because the Nebius client
    raises :class:`SemanticError` (which halts the run) for the same
    conditions half-way through an apply.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re
import shlex

from typing import Any, Dict, List, Optional, Tuple

import yaml

from ccai.provisioning.venues.nebius.nebiusownership import rule_problems


# AttachedFilesystemSpec.mount_tag is at most 37 characters (the restclient's
# vmsgroup.MOUNT_TAG_MAX_LENGTH, from nebius/compute/v1/instance.proto).
MOUNT_TAG_MAX_LENGTH = 37

# fstab options used when a mount declares none.  "nofail" keeps a VM
# bootable when the filesystem is missing (docs.nebius.com/compute/storage/
# use: "Do not omit nofail").
DEFAULT_MOUNT_OPTIONS = ("rw", "nofail")

# A cloud-config document that sets top-level ssh_authorized_keys; the client
# refuses to add the run's SSH key to such a document (vmsgroup.py).
_TOP_LEVEL_SSH_KEYS = re.compile(r"^ssh_authorized_keys\s*:", re.MULTILINE)

_MOUNT_TAG_INVALID = re.compile(r"[^a-z0-9_-]+")

CLOUD_CONFIG_HEADER = "#cloud-config"


def is_cloud_config(*, document: Optional[str]) -> bool:
    """
        Return whether a user-data document is ``#cloud-config``.

        :param document: The user data, or ``None``.

        :returns: ``True`` when its first line is ``#cloud-config``.
    """
    if document is None:
        rtnval = False
        return rtnval
    first_line = document.lstrip().split("\n", 1)[0].strip()
    rtnval = (first_line == CLOUD_CONFIG_HEADER)
    return rtnval


def mount_tag_for(*, filesystem_name: str) -> str:
    """
        Derive the virtiofs mount tag a shared filesystem is attached under.

        :param filesystem_name: The neutral CloudSharedFilesystem name.

        :returns: The lower-cased name with characters other than
            ``[a-z0-9_-]`` replaced by ``-``, cut to 37 characters.
    """
    tag = _MOUNT_TAG_INVALID.sub("-", filesystem_name.strip().lower())
    tag = tag.strip("-")[:MOUNT_TAG_MAX_LENGTH]
    rtnval = tag
    return rtnval


def _field(*, entry: Any, name: str) -> Any:
    """
        Read a field from a dict or an object.

        :param entry: A dict or a schema object.
        :param name: The field name.

        :returns: The value, or ``None``.
    """
    if isinstance(entry, dict):
        rtnval = entry.get(name, None)
    else:
        rtnval = getattr(entry, name, None)
    return rtnval


def _mount_options(*, options: Any) -> str:
    """
        Build the fstab option string of a mount, always with ``nofail``.

        :param options: The declared option list, or ``None``.

        :returns: The comma-joined options.
    """
    effective = [str(opt).strip() for opt in (options or [])
                 if len(str(opt).strip()) > 0]
    if len(effective) == 0:
        effective = list(DEFAULT_MOUNT_OPTIONS)
    if "nofail" not in effective:
        effective.append("nofail")
    rtnval = ",".join(effective)
    return rtnval


def filesystem_mounts(*, spec: Any
                      ) -> Tuple[Dict[str, List[Dict[str, Any]]],
                                 List[Dict[str, str]]]:
    """
        Work out which instances a shared filesystem is attached to.

        Nebius has no mount targets: a filesystem is attached to an instance
        (``InstanceSpec.filesystems``, ``vms.attach_filesystem``) and mounted
        in the guest with ``mount -t virtiofs <tag> <path>``.  The neutral
        model names the instances two ways, both honoured:

        - ``CloudSharedFilesystem.mount_targets`` and
          ``CloudInstance.shared_fs_mounts`` entries (``SharedFsMountSpec``:
          ``target_instance``, ``mount_path``, ``mount_options``);
        - a ``mount_targets`` dict ``{subnet, mount_path}`` (the shape earlier
          releases of this venue read): every spec instance in that subnet.

        :param spec: The NebiusSpec.

        :returns: ``(mounts, problems)``: instance name to its mount dicts
            (``filesystem``, ``filesystem_id``, ``tag``, ``path``,
            ``options``), and ``{"resource", "error"}`` problems.
    """
    problems: List[Dict[str, str]] = []
    mounts: Dict[str, List[Dict[str, Any]]] = {}

    filesystems: Dict[str, Any] = {}
    tags: Dict[str, str] = {}
    for sfs in spec.shared_filesystems:
        if sfs.existing_id is None or len(sfs.existing_id) == 0:
            # Shared filesystems are attach-only: the venue never creates
            # one, it attaches an existing filesystem to instances.
            problems.append({"resource": sfs.name, "error": (
                "Nebius shared FS is attach-only in v1; set existing_id.")})
            continue
        filesystems[sfs.name] = sfs
        tag = mount_tag_for(filesystem_name=sfs.name)
        if len(tag) == 0:
            problems.append({"resource": sfs.name, "error": (
                "The shared filesystem name gives no usable Nebius mount "
                "tag (letters, digits, '-' and '_').")})
        elif tag in tags:
            problems.append({"resource": sfs.name, "error": (
                "The shared filesystem's Nebius mount tag {!r} is the same "
                "as {!r}'s; rename one of them.").format(tag, tags[tag])})
        else:
            tags[tag] = sfs.name

    instance_names = set(inst.name for inst in spec.instances)

    def _add(*, instance_name: str, sfs: Any, path: Any, options: Any,
             referrer: str) -> None:
        if path is not None:
            path = str(path)
            if not path.startswith("/") or re.search(r"\s", path):
                problems.append({"resource": referrer, "error": (
                    "Mount path {!r} must be an absolute path without "
                    "whitespace.").format(path)})
                return
        option_text = _mount_options(options=options)
        if "ro" in option_text.split(","):
            problems.append({"resource": referrer, "error": (
                "Shared filesystem {} is mounted read-only; Nebius attaches "
                "filesystems only READ_WRITE. Drop the 'ro' option (mount "
                "permissions can be restricted in the guest).").format(
                    sfs.name)})
            return
        if re.search(r"\s", option_text):
            problems.append({"resource": referrer, "error": (
                "Mount options {!r} must not contain whitespace.").format(
                    option_text)})
            return
        entries = mounts.setdefault(instance_name, [])
        for entry in entries:
            if entry["filesystem"] == sfs.name:
                if entry["path"] != path:
                    problems.append({"resource": referrer, "error": (
                        "Shared filesystem {} is mounted on instance {} at "
                        "two paths ({} and {}).").format(
                            sfs.name, instance_name, entry["path"], path)})
                return
        entries.append({
            "filesystem": sfs.name,
            "filesystem_id": sfs.existing_id,
            "tag": mount_tag_for(filesystem_name=sfs.name),
            "path": path,
            "options": option_text,
        })
        return

    for sfs in filesystems.values():
        for mount in sfs.mount_targets or []:
            target = _field(entry=mount, name="target_instance")
            if target is not None:
                if target not in instance_names:
                    problems.append({"resource": sfs.name, "error": (
                        "Shared filesystem mount targets unknown instance: "
                        "{}.").format(target)})
                    continue
                _add(instance_name=target, sfs=sfs,
                     path=_field(entry=mount, name="mount_path"),
                     options=_field(entry=mount, name="mount_options"),
                     referrer=sfs.name)
                continue
            subnet = _field(entry=mount, name="subnet")
            members = [inst for inst in spec.instances
                       if inst.subnet == subnet]
            if subnet is None or \
                    subnet not in set(s.name for s in spec.subnets):
                problems.append({"resource": sfs.name, "error": (
                    "Mount target names neither a declared instance "
                    "(target_instance) nor a declared subnet: {}.").format(
                        subnet)})
                continue
            for inst in members:
                _add(instance_name=inst.name, sfs=sfs,
                     path=_field(entry=mount, name="mount_path"),
                     options=_field(entry=mount, name="mount_options"),
                     referrer=sfs.name)

    for inst in spec.instances:
        for mount in inst.shared_fs_mounts or []:
            fs_name = _field(entry=mount, name="filesystem_name")
            sfs = filesystems.get(fs_name, None)
            if sfs is None:
                problems.append({"resource": inst.name, "error": (
                    "Instance mounts unknown shared filesystem: {}.").format(
                        fs_name)})
                continue
            target = _field(entry=mount, name="target_instance") or inst.name
            if target not in instance_names:
                problems.append({"resource": inst.name, "error": (
                    "Shared filesystem mount targets unknown instance: "
                    "{}.").format(target)})
                continue
            _add(instance_name=target, sfs=sfs,
                 path=_field(entry=mount, name="mount_path"),
                 options=_field(entry=mount, name="mount_options"),
                 referrer=inst.name)

    rtnval = (mounts, problems)
    return rtnval


def missing_filesystems(*, vm: Any, mounts: List[Dict[str, Any]]
                        ) -> List[Dict[str, Any]]:
    """
        List the mounts whose filesystem an existing VM does not have.

        :param vm: The existing ``NebiusVm`` (``filesystem_ids`` from
            ``InstanceSpec.filesystems``).
        :param mounts: The instance's mount dicts from
            :func:`filesystem_mounts`.

        :returns: The mounts to attach.
    """
    present = set(getattr(vm, "filesystem_ids", None) or [])
    rtnval = [mount for mount in mounts
              if mount["filesystem_id"] not in present]
    return rtnval


def mounts_cloud_init(*, mounts: List[Dict[str, Any]]
                      ) -> Optional[Dict[str, Any]]:
    """
        Build the cloud-init fragment that mounts an instance's filesystems.

        Each mount with a path gets a ``/etc/fstab`` line
        ``<tag> <path> virtiofs <options> 0 0`` (the form
        docs.nebius.com/compute/storage/use gives) and a mount attempt.  A new
        VM gets its filesystems at creation (``NebiusVmSpec.filesystems``), so
        they mount at first boot; ``nofail`` keeps a VM bootable when a
        filesystem is missing.

        :param mounts: The instance's mount dicts from
            :func:`filesystem_mounts`.

        :returns: A ``{"runcmd": [...]}`` fragment, or ``None`` when no mount
            has a path.
    """
    commands: List[Any] = []
    for mount in mounts:
        path = mount.get("path", None)
        if path is None:
            continue
        line = "{} {} virtiofs {} 0 0".format(mount["tag"], path,
                                             mount["options"])
        script = (
            "mkdir -p {path} && "
            "(grep -qsF {line} /etc/fstab || echo {line} >> /etc/fstab) && "
            "(mount {path} || true)"
        ).format(path=shlex.quote(path), line=shlex.quote(line))
        commands.append(["sh", "-c", script])
    if len(commands) == 0:
        rtnval: Optional[Dict[str, Any]] = None
        return rtnval
    rtnval = {"runcmd": commands}
    return rtnval


def _instance_problems(*, spec: Any,
                       mounts: Dict[str, List[Dict[str, Any]]]
                       ) -> List[Dict[str, str]]:
    """
        Check instance security groups and user data.

        :param spec: The NebiusSpec.
        :param mounts: The filesystem mounts per instance.

        :returns: ``{"resource", "error"}`` problems.
    """
    problems: List[Dict[str, str]] = []
    subnet_network = dict((s.name, s.network) for s in spec.subnets)
    sg_network = dict((sg.name, sg.network) for sg in spec.security_groups)

    for inst in spec.instances:
        # MYT-227: the groups go on the instance's network interface
        # (NetworkInterfaceSpec.security_groups), so each must be declared
        # and belong to the network of the instance's subnet.
        for sg_name in inst.security_groups or []:
            if sg_name not in sg_network:
                problems.append({"resource": inst.name, "error": (
                    "Instance references unknown security group: "
                    "{}.").format(sg_name)})
                continue
            network = subnet_network.get(inst.subnet, None)
            if network is not None and sg_network[sg_name] != network:
                problems.append({"resource": inst.name, "error": (
                    "Security group {} belongs to network {}, but the "
                    "instance's subnet {} is in network {}; Nebius attaches "
                    "only groups of the interface's network.").format(
                        sg_name, sg_network[sg_name], inst.subnet, network)})

        raw = inst.user_data_script
        if raw is None or not is_cloud_config(document=raw):
            continue
        managed = inst.vpn_join is not None or \
            len(inst.python_environments or []) > 0
        if managed:
            continue
        # The script is sent as the instance's own cloud-config document.
        if inst.keypair is not None and \
                _TOP_LEVEL_SSH_KEYS.search(raw) is not None:
            problems.append({"resource": inst.name, "error": (
                "user_data_script is cloud-config that already sets "
                "ssh_authorized_keys, and the instance declares key pair "
                "{}; Nebius installs SSH keys only through cloud-init, so "
                "list the key in the document or drop keypair.").format(
                    inst.keypair)})
        if len(mounts.get(inst.name, [])) > 0:
            parsed: Any = None
            try:
                parsed = yaml.safe_load(raw)
            except yaml.YAMLError:
                parsed = None
            if not isinstance(parsed, dict):
                problems.append({"resource": inst.name, "error": (
                    "user_data_script starts with #cloud-config but is not "
                    "a YAML mapping, so the shared-filesystem mounts cannot "
                    "be added to it.")})
    rtnval = problems
    return rtnval


def _duplicate_name_problems(*, spec: Any) -> List[Dict[str, str]]:
    """
        Report neutral subnet / security-group names used twice.

        Nebius subnet and security-group names are unique per project (the
        client answers a clash with a 409 conflict), and the venue derives
        their names from the neutral names, so those must be unique within a
        spec even across networks.

        :param spec: The NebiusSpec.

        :returns: ``{"resource", "error"}`` problems.
    """
    problems: List[Dict[str, str]] = []
    for kind, items in (("subnet", spec.subnets),
                        ("security group", spec.security_groups)):
        seen = set()
        for item in items:
            if item.name in seen:
                problems.append({"resource": item.name, "error": (
                    "The {} name is used twice; Nebius {} names are unique "
                    "per project.").format(kind, kind)})
            seen.add(item.name)
    rtnval = problems
    return rtnval


def preflight_problems(*, spec: Any) -> List[Dict[str, str]]:
    """
        Run every static Nebius check on a spec.

        :param spec: The NebiusSpec.

        :returns: ``{"resource", "error"}`` problems; empty when the spec
            maps onto the public Nebius API.
    """
    problems: List[Dict[str, str]] = _duplicate_name_problems(spec=spec)
    for sg in spec.security_groups:
        for line in rule_problems(sg=sg):
            problems.append({"resource": sg.name, "error": line})
    mounts, mount_problems = filesystem_mounts(spec=spec)
    problems.extend(mount_problems)
    problems.extend(_instance_problems(spec=spec, mounts=mounts))
    rtnval = problems
    return rtnval


__all__ = ["DEFAULT_MOUNT_OPTIONS", "MOUNT_TAG_MAX_LENGTH",
           "filesystem_mounts", "is_cloud_config", "missing_filesystems",
           "mount_tag_for",
           "mounts_cloud_init", "preflight_problems"]
