"""
    .. module:: vsguestcustomrenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VsGuestCustomRenderer — builds the guest-customisation payload
        (cloud-init for Linux, sysprep for Windows) for a CloudInstance,
        injecting CloudKeyPair material and VPNJoinSpec bootstrap.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import os
import posixpath
import shlex

from typing import Any, Dict, List, Optional

import yaml

from ccai.provisioning.cloudinit.cloudinitmerge import merge_cloud_init_fragments
from ccai.provisioning.cloudinit.pythonenvcloudinitrenderer import (
    render_python_env_cloud_init
)
from ccai.provisioning.cloudinit.vpncloudinitrenderer import (
    is_windows_family, render_vsphere_guest_customization
)
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.venues.vsphere.vserrors import VsValidationError
from ccai.provisioning.model.vpn.twingatejoin import TwingateConnectorKey


class VsGuestCustomization:
    """
        Resolved guest-customisation payload for a single VM.

        Carries the rendered hostname, the guest OS family (``linux`` or
        ``windows``), and the bootstrap expressed the way
        restclient-vsphere's ``VmGuestCustomizationSpec`` carries it:
        ``ssh_authorized_keys`` and ``run_command_scripts`` (first-boot
        commands; files, packages and users of the cloud-config are written
        out as commands).  ``cloud_init_user_data`` keeps the equivalent
        ``#cloud-config`` document (Linux) or command list (Windows) for
        reference; vCenter is never sent it.
    """

    def __init__(self, *, hostname: str, guest_os_family: str,
                 cloud_init_user_data: str,
                 raw_payload: Dict[str, Any],
                 ssh_authorized_keys: Optional[List[str]] = None,
                 run_command_scripts: Optional[List[str]] = None) -> None:
        """
            Construct a VsGuestCustomization.

            :param hostname: The rendered guest hostname.
            :param guest_os_family: ``linux`` or ``windows``.
            :param cloud_init_user_data: The rendered user-data body.
            :param raw_payload: The structured payload dict.
            :param ssh_authorized_keys: Public keys for the image's default
                                        user.
            :param run_command_scripts: First-boot commands, in order.
        """
        self.hostname: str = hostname
        self.guest_os_family: str = guest_os_family
        self.cloud_init_user_data: str = cloud_init_user_data
        self.raw_payload: Dict[str, Any] = raw_payload
        self.ssh_authorized_keys: List[str] = list(
            ssh_authorized_keys if ssh_authorized_keys is not None else [])
        self.run_command_scripts: List[str] = list(
            run_command_scripts if run_command_scripts is not None else [])
        return

    def to_spec_fields(self) -> Dict[str, Any]:
        """
            Return the ``VmGuestCustomizationSpec`` fields for this payload.

            :returns: A dict with ``hostname``, ``ssh_authorized_keys`` and
                ``run_command_scripts``.
        """
        rtnval: Dict[str, Any] = {"hostname": self.hostname}
        if len(self.ssh_authorized_keys) > 0:
            rtnval["ssh_authorized_keys"] = list(self.ssh_authorized_keys)
        if len(self.run_command_scripts) > 0:
            rtnval["run_command_scripts"] = list(self.run_command_scripts)
        return rtnval


# cloud-config keys the command translation understands.
_TRANSLATABLE_CLOUD_CONFIG_KEYS = ("package_update", "packages", "users",
                                   "write_files", "runcmd")

# Refreshes the package index (``package_update: true``) when no package
# install follows; the install command refreshes it itself.
_PACKAGE_UPDATE_COMMAND = ("if command -v apt-get >/dev/null 2>&1; then "
                           "apt-get update; "
                           "elif command -v dnf >/dev/null 2>&1; then "
                           "dnf makecache; else yum makecache; fi")


def _package_install_command(*, packages: List[str]) -> str:
    """
        Render a package-manager-neutral install command.

        :param packages: Package names.

        :returns: A ``sh`` command installing the packages with apt-get, dnf
            or yum, whichever the image has.
    """
    names = " ".join(shlex.quote(name) for name in packages)
    rtnval = ("if command -v apt-get >/dev/null 2>&1; then "
              "apt-get update && DEBIAN_FRONTEND=noninteractive "
              "apt-get install -y {0}; "
              "elif command -v dnf >/dev/null 2>&1; then dnf install -y {0}; "
              "else yum install -y {0}; fi").format(names)
    return rtnval


def _write_file_command(*, entry: Dict[str, Any]) -> str:
    """
        Render a cloud-config ``write_files`` entry as a shell command.

        The content travels base64-encoded and is written with a private
        umask before the requested mode and owner are applied, so a secret
        file is never readable by others.

        :param entry: The ``write_files`` entry (``path``, ``content``,
            optional ``permissions`` / ``owner``).

        :returns: The command.
    """
    path = entry["path"]
    content = entry.get("content", "")
    if isinstance(content, str):
        content = content.encode("utf-8")
    encoded = base64.b64encode(content).decode("ascii")
    quoted_path = shlex.quote(path)

    parts = ["mkdir -p {}".format(shlex.quote(posixpath.dirname(path) or "/")),
             "(umask 077 && printf %s {} | base64 -d > {})".format(
                 shlex.quote(encoded), quoted_path)]
    permissions = entry.get("permissions", None)
    if permissions is not None:
        parts.append("chmod {} {}".format(shlex.quote(str(permissions)),
                                          quoted_path))
    owner = entry.get("owner", None)
    if owner is not None:
        parts.append("chown {} {}".format(shlex.quote(str(owner)),
                                          quoted_path))
    rtnval = " && ".join(parts)
    return rtnval


def _user_commands(*, user: Dict[str, Any]) -> List[str]:
    """
        Render a cloud-config ``users`` entry as shell commands.

        :param user: The user entry (``name``, optional ``shell``, ``sudo``,
            ``ssh_authorized_keys``).

        :returns: The commands creating the user, its sudoers drop-in and its
            ``authorized_keys``.
    """
    name = user["name"]
    quoted = shlex.quote(name)
    shell = user.get("shell", "/bin/bash")

    rtnval = ["id -u {0} >/dev/null 2>&1 || useradd -m -s {1} {0}".format(
        quoted, shlex.quote(shell))]

    sudo = user.get("sudo", None)
    if sudo is not None:
        sudoers_path = "/etc/sudoers.d/90-ccai-{}".format(name)
        rtnval.append(_write_file_command(entry={
            "path": sudoers_path, "permissions": "0440", "owner": "root:root",
            "content": "{} {}\n".format(name, sudo)}))

    keys = user.get("ssh_authorized_keys", None)
    if keys is not None and len(keys) > 0:
        home = "/home/{}".format(name)
        rtnval.append("mkdir -p {0}/.ssh && chmod 0700 {0}/.ssh".format(
            shlex.quote(home)))
        rtnval.append(_write_file_command(entry={
            "path": "{}/.ssh/authorized_keys".format(home),
            "permissions": "0600", "owner": "{0}:{0}".format(name),
            "content": "\n".join(keys) + "\n"}))
        rtnval.append("chown {0}:{0} {1}/.ssh".format(quoted,
                                                     shlex.quote(home)))
    return rtnval


def cloud_config_to_commands(*, cloud_init: Dict[str, Any]) -> List[str]:
    """
        Express a cloud-config document as first-boot shell commands.

        restclient-vsphere's ``VmGuestCustomizationSpec`` has no pre-rendered
        user-data passthrough; the bootstrap travels as
        ``run_command_scripts`` instead.  ``packages`` become one install
        command (``package_update`` alone becomes an index refresh),
        ``users`` and ``write_files`` become commands that create
        them, and ``runcmd`` entries follow in order (list entries are
        shell-quoted).

        :param cloud_init: The cloud-config document dict.

        :returns: The commands, in cloud-init's module order.

        :raises: :class:`VsValidationError` when the document carries a key
            the translation cannot express (nothing is silently dropped).
    """
    unknown = sorted(key for key in cloud_init.keys()
                     if key not in _TRANSLATABLE_CLOUD_CONFIG_KEYS)
    if len(unknown) > 0:
        err_msg_lines = ["The vSphere guest bootstrap cannot express these "
                         "cloud-config keys as first-boot commands."]
        err_msg_lines.append("KEYS: {}".format(", ".join(unknown)))
        err_msg = os.linesep.join(err_msg_lines)
        raise VsValidationError(err_msg)

    rtnval: List[str] = []

    packages = cloud_init.get("packages", None)
    if packages is not None and len(packages) > 0:
        rtnval.append(_package_install_command(packages=list(packages)))
    elif cloud_init.get("package_update", False) is True:
        rtnval.append(_PACKAGE_UPDATE_COMMAND)

    for user in cloud_init.get("users", None) or []:
        for command in _user_commands(user=user):
            rtnval.append(command)

    for entry in cloud_init.get("write_files", None) or []:
        rtnval.append(_write_file_command(entry=entry))

    for command in cloud_init.get("runcmd", None) or []:
        if isinstance(command, (list, tuple)):
            rtnval.append(shlex.join(str(part) for part in command))
        else:
            rtnval.append(str(command))

    return rtnval


def _guest_os_family_for(*, image_family: str) -> str:
    """
        Classify a neutral image family as a vSphere guest OS family.

        :param image_family: The neutral image family.

        :returns: ``windows`` or ``linux``.
    """
    if is_windows_family(image_family=image_family):
        rtnval = "windows"
        return rtnval
    rtnval = "linux"
    return rtnval


def _merge_keypair_users(*, cloud_init: Dict[str, Any],
                         public_key_material: Optional[str]) -> None:
    """
        Inject a CloudKeyPair public key into the cloud-init ``users`` block.

        :param cloud_init: The cloud-init document dict (modified in place).
        :param public_key_material: OpenSSH public key string, or None.
    """
    if public_key_material is None or len(public_key_material) == 0:
        return

    users = cloud_init.get("users", None)
    if users is None:
        users = []
        cloud_init["users"] = users

    users.append({
        "name": "ccai",
        "sudo": "ALL=(ALL) NOPASSWD:ALL",
        "shell": "/bin/bash",
        "ssh_authorized_keys": [public_key_material],
    })
    return


class VsGuestCustomRenderer:
    """
        Builds the guest-customisation payload for a :class:`CloudInstance`.

        Linux instances receive a cloud-init ``#cloud-config`` body; Windows
        instances receive a sysprep run-once command list.  When the
        instance carries a ``vpn_join`` the M6 ``render_cloud_init`` helper's
        VPN bootstrap is woven into the same payload, so the VPN join travels
        through guest customisation identically to AWS user-data.
    """

    def render(self, *, instance: CloudInstance,
               keypair_material: Optional[str] = None,
               authkey: Optional[str] = None) -> VsGuestCustomization:
        """
            Render the guest-customisation payload for an instance.

            :param instance: The CloudInstance being realised.
            :param keypair_material: Optional OpenSSH public key for the
                                     instance's CloudKeyPair.
            :param authkey: Optional minted VPN auth-key / connector token.

            :returns: A :class:`VsGuestCustomization`.
        """
        image_family = instance.image.family
        guest_os_family = _guest_os_family_for(image_family=image_family)

        if instance.vpn_join is not None:
            rendered_hostname = instance.vpn_join.hostname_template.replace(
                "{instance_name}", instance.name
            )
            if isinstance(authkey, TwingateConnectorKey):
                # D80: the connector name, rendered with the run id.
                rendered_hostname = authkey.connector_name
            effective_authkey = authkey if authkey is not None else ""
            payload = render_vsphere_guest_customization(
                spec=instance.vpn_join,
                authkey=effective_authkey,
                rendered_hostname=rendered_hostname,
                image_family=image_family,
            )
        else:
            rendered_hostname = instance.name
            payload = {"hostname": rendered_hostname}
            if guest_os_family == "linux":
                payload["userData"] = {"write_files": [], "runcmd": []}
            else:
                payload["runOnceCommands"] = []

        if guest_os_family == "linux":
            cloud_init = payload.get("userData", {})
            # Python environments are a Linux-only first-boot fragment;
            # merge it ahead of the raw script so the script can rely on
            # the environments existing.
            python_environments = instance.python_environments
            if python_environments is not None and len(python_environments) > 0:
                python_fragment = render_python_env_cloud_init(
                    specs=python_environments, image_family=image_family,
                )
                cloud_init = merge_cloud_init_fragments(cloud_init, python_fragment)
                payload["userData"] = cloud_init
            if instance.user_data_script is not None and len(instance.user_data_script) > 0:
                extra_runcmd = cloud_init.get("runcmd", None)
                if extra_runcmd is None:
                    extra_runcmd = []
                    cloud_init["runcmd"] = extra_runcmd
                extra_runcmd.append(["sh", "-c", instance.user_data_script])
            _merge_keypair_users(cloud_init=cloud_init,
                                 public_key_material=keypair_material)
            body_lines: List[str] = ["#cloud-config"]
            body_lines.append(yaml.safe_dump(cloud_init, sort_keys=False))
            user_data = "\n".join(body_lines)
            commands = cloud_config_to_commands(cloud_init=cloud_init)
            ssh_keys: List[str] = []
            if keypair_material is not None and len(keypair_material) > 0:
                ssh_keys.append(keypair_material)
        else:
            commands = list(payload.get("runOnceCommands", []))
            user_data = os.linesep.join(commands)
            ssh_keys = []
            if keypair_material is not None and len(keypair_material) > 0:
                ssh_keys.append(keypair_material)

        rtnval = VsGuestCustomization(
            hostname=rendered_hostname,
            guest_os_family=guest_os_family,
            cloud_init_user_data=user_data,
            raw_payload=payload,
            ssh_authorized_keys=ssh_keys,
            run_command_scripts=commands,
        )
        return rtnval
