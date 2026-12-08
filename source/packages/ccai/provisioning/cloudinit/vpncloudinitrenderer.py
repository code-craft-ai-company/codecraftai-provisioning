"""
    .. module:: vpncloudinitrenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Renderer producing cloud-init payloads for VPN-join bootstrap.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import posixpath
import shlex

from typing import Any, Dict, List, Optional

from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.cloudinit.cloudinitrenderererror import (
    CloudInitRendererError
)
from ccai.provisioning.cloudinit.twingateconnectorsettings import (
    TwingateConnectorSettings
)
from ccai.provisioning.cloudinit.secretquoting import (
    quote_for_shell, write_authkey_file_block
)
from ccai.provisioning.model.cloud.imagefamily import (
    ImageFamily, normalize_family
)
from ccai.provisioning.model.vpn.twingatejoin import TwingateConnectorKey


#: Twingate's connector setup script for Linux hosts.  It installs the
#: ``twingate-connector`` package from packages.twingate.com (apt or dnf),
#: writes ``/etc/twingate/connector.conf`` from ``TWINGATE_NETWORK`` /
#: ``TWINGATE_ACCESS_TOKEN`` / ``TWINGATE_REFRESH_TOKEN`` in its environment
#: (mode 0600) and runs ``systemctl enable --now twingate-connector``; it
#: refuses to run when ``connector.conf`` already exists.  (Script as served
#: on 2026-12-07, sha256 61f073e2...0902cbe0; the file format and service name
#: are documented at https://www.twingate.com/docs/connectors-on-linux.)
TWINGATE_SETUP_SCRIPT_URL = "https://binaries.twingate.com/connector/setup.sh"

#: Where cloud-init writes the connector settings, and where the bring-up
#: script parks them while the setup script runs.
TWINGATE_CONNECTOR_CONF = "/etc/twingate/connector.conf"
TWINGATE_STAGED_CONF = "/etc/twingate/connector.conf.ccai-staged"


# The family vocabulary is owned by ``ImageFamily``; venues hand the
# renderer ``CloudImage.family``, which is always a canonical token
# (``amazon-linux``, not ``amazonlinux``).  Aliases are still accepted
# because ``normalize_family`` resolves them.  Every Linux member is
# supported: the Tailscale and Twingate install scripts detect the
# distribution themselves.
SUPPORTED_WINDOWS_FAMILIES = frozenset({ImageFamily.WINDOWS_SERVER.value})
SUPPORTED_LINUX_FAMILIES = frozenset(
    member.value for member in ImageFamily
    if member.value not in SUPPORTED_WINDOWS_FAMILIES
)


#: Every character the PowerShell tokenizer accepts as a single quote.
POWERSHELL_SINGLE_QUOTE_CHARACTERS = "'\u2018\u2019\u201a\u201b"


def _validate_image_family(*, image_family: str) -> ImageFamily:
    """
        Resolve the image family onto its canonical member.

        An unknown family is a :class:`SchemaSemanticError` from
        :func:`normalize_family` — the caller is using the model
        incorrectly — and it propagates unchanged.  Semantic errors derive
        from ``BaseException`` on purpose so that misuse stops the run
        rather than being downgraded into a catchable renderer error.

        :param image_family: Canonical token or alias.

        :returns: The canonical ImageFamily member.

        :raises: SchemaSemanticError (propagated from ``normalize_family``)
    """
    rtnval = normalize_family(value=image_family)
    return rtnval


def is_windows_family(*, image_family: str) -> bool:
    """
        Whether a family token or alias denotes a Windows guest.

        :param image_family: Canonical token or alias.

        :returns: True for ``windows-server`` and its aliases.

        :raises: SchemaSemanticError (unknown family)
    """
    family = _validate_image_family(image_family=image_family)
    rtnval = family == ImageFamily.WINDOWS_SERVER
    return rtnval


def _install_command_for(*, image_family: str, provider: str) -> List[Any]:
    """
        Return the cloud-init runcmd entry that installs the daemon.

        Only Tailscale has a separate install entry: the Twingate setup script
        must run after the connector settings are staged, so it runs inside
        the Twingate bring-up script (:func:`_build_twingate_bringup`).

        :param image_family: One of the supported Linux families.
        :param provider: tailscale.

        :returns: A runcmd list entry.

        :raises: CloudInitRendererError for any other provider.
    """
    _validate_image_family(image_family=image_family)
    if provider != "tailscale":
        err_msg = "No separate install command for provider {!r}.".format(
            provider)
        raise CloudInitRendererError(err_msg)
    rtnval = ["sh", "-c", "curl -fsSL https://tailscale.com/install.sh | sh"]
    return rtnval


def _build_tailscale_bringup(*, rendered_hostname: str,
                             advertise_tags: List[str],
                             advertise_routes: List[str],
                             exit_node: bool) -> str:
    """
        Build the tailscale bring-up script body.

        Auth key is read from a root-only file at runtime, never
        interpolated into the YAML scalar.  Hostname and tags are quoted
        with shell-safe single quotes against injection.

        :param rendered_hostname: Hostname for ``--hostname``.
        :param advertise_tags: List of tag strings.
        :param advertise_routes: List of CIDR strings.
        :param exit_node: Whether to advertise as exit node.

        :returns: The shell script body.
    """
    host_quoted = quote_for_shell(value=rendered_hostname)
    tag_joined = ",".join(advertise_tags)
    tag_quoted = quote_for_shell(value=tag_joined)

    lines: List[str] = []
    lines.append("#!/bin/bash")
    lines.append("set -euo pipefail")
    lines.append("AUTHKEY=\"$(cat /etc/tailscale/authkey)\"")
    lines.append("HOST={}".format(host_quoted))
    lines.append("TAGS={}".format(tag_quoted))
    cmd_parts = [
        "tailscale up",
        "  --auth-key=\"${AUTHKEY}\"",
        "  --hostname=\"${HOST}\"",
        "  --advertise-tags=\"${TAGS}\"",
    ]

    if len(advertise_routes) > 0:
        routes_joined = ",".join(advertise_routes)
        routes_quoted = quote_for_shell(value=routes_joined)
        lines.append("ROUTES={}".format(routes_quoted))
        cmd_parts.append("  --advertise-routes=\"${ROUTES}\"")

    if exit_node is True:
        cmd_parts.append("  --advertise-exit-node")

    lines.append(" \\\n".join(cmd_parts))
    rtnval = "\n".join(lines) + "\n"
    return rtnval


def _build_twingate_bringup() -> str:
    """
        Build the Twingate connector bring-up script.

        cloud-init writes the connector settings to ``connector.conf``
        (root-only).  Twingate's setup script refuses to run when that file
        exists and writes it itself from its environment, so the bring-up
        script moves the file aside, reads the three documented settings into
        the environment of the setup script only (each line split on the
        first ``=``, never evaluated by the shell, never on a command line),
        runs the setup script (which installs the package, writes
        ``connector.conf`` 0600 and enables and starts
        ``twingate-connector``) and deletes the staged copy.  The script never
        echoes a setting and does not trace (``set -x``), so the tokens do not
        reach cloud-init's output log.  When the setup fails the staged file
        stays (root-only) for a retry.

        :returns: The shell script body.
    """
    staged = quote_for_shell(value=TWINGATE_STAGED_CONF)
    conf = quote_for_shell(value=TWINGATE_CONNECTOR_CONF)
    url = quote_for_shell(value=TWINGATE_SETUP_SCRIPT_URL)
    lines: List[str] = []
    lines.append("#!/bin/bash")
    lines.append("set -euo pipefail")
    lines.append("umask 077")
    lines.append("if [ -f {conf} ]; then mv -f {conf} {staged}; fi".format(
        conf=conf, staged=staged))
    lines.append("while IFS= read -r line || [ -n \"$line\" ]; do")
    lines.append("    key=\"${line%%=*}\"")
    lines.append("    value=\"${line#*=}\"")
    lines.append("    case \"$key\" in")
    lines.append("        TWINGATE_NETWORK|TWINGATE_ACCESS_TOKEN|TWINGATE_REFRESH_TOKEN)")
    lines.append("            export \"$key=$value\" ;;")
    lines.append("    esac")
    lines.append("done < {staged}".format(staged=staged))
    lines.append("curl -fsSL {url} | bash".format(url=url))
    lines.append("unset TWINGATE_NETWORK TWINGATE_ACCESS_TOKEN "
                 "TWINGATE_REFRESH_TOKEN")
    lines.append("rm -f {staged}".format(staged=staged))
    lines.append("systemctl enable --now twingate-connector")
    rtnval = "\n".join(lines) + "\n"
    return rtnval


def _resolve_twingate_connector(*, authkey: Optional[str],
                                twingate_connector: Optional[TwingateConnectorSettings]
                                ) -> TwingateConnectorSettings:
    """
        The connector settings of a Twingate join: given directly, or from
        the :class:`TwingateConnectorKey` that ``mint_vpn_authkey`` returned
        (resolving it creates the connector and generates its tokens, D80).

        :param authkey: What the venue minted for the instance.
        :param twingate_connector: Settings given directly, or None.

        :returns: The settings.

        :raises: CloudInitRendererError when neither is available.
    """
    if twingate_connector is not None:
        rtnval = twingate_connector
        return rtnval

    if isinstance(authkey, TwingateConnectorKey):
        tokens = authkey.resolve_twingate_connector()
        rtnval = TwingateConnectorSettings(network=tokens.network,
                                           access_token=tokens.access_token,
                                           refresh_token=tokens.refresh_token)
        return rtnval

    raise CloudInitRendererError(
        "A Twingate join needs TwingateConnectorSettings (network, access "
        "token, refresh token) or the connector key mint_vpn_authkey returns "
        "for it."
    )


def render_cloud_init(*, spec: VPNJoinSpec, authkey: Optional[str],
                      rendered_hostname: str,
                      image_family: str,
                      twingate_connector: Optional[TwingateConnectorSettings] = None
                      ) -> Dict[str, Any]:
    """
        Render the cloud-init YAML fragment for the given VPN join spec.

        :param spec: The VPNJoinSpec.
        :param authkey: Minted auth key (Tailscale), or the
                        :class:`TwingateConnectorKey` of a Twingate join.
        :param rendered_hostname: Hostname computed from the host template.
        :param image_family: Image family (ubuntu, debian, rhel, ...).
        :param twingate_connector: The connector settings of a Twingate join
                                   (when not given, they come from the
                                   connector key in ``authkey``).

        :returns: A dict suitable for ``yaml.safe_dump``.
        :raises: CloudInitRendererError
    """
    _validate_image_family(image_family=image_family)

    advertise_tags = list(spec.advertise_tags) if spec.advertise_tags is not None else []
    advertise_routes = list(spec.advertise_routes) if spec.advertise_routes is not None else []

    write_files: List[Dict[str, Any]] = []
    runcmd: List[Any] = []

    if spec.provider == "tailscale":
        # MYT-076: there is no placeholder key.  The venues mint through
        # venues.vpnauthkeys.mint_vpn_authkey, which refuses to return an
        # empty key; None or "" (nothing minted) is rejected here.
        if authkey is None or len(authkey) == 0:
            raise CloudInitRendererError(
                "A Tailscale join needs a minted auth key."
            )
        write_files.append(write_authkey_file_block(authkey=authkey))
        bringup = _build_tailscale_bringup(
            rendered_hostname=rendered_hostname,
            advertise_tags=advertise_tags,
            advertise_routes=advertise_routes,
            exit_node=spec.exit_node,
        )
        write_files.append({
            "path": "/etc/tailscale/bringup.sh",
            "owner": "root:root",
            "permissions": "0700",
            "content": bringup,
        })
        runcmd.append(_install_command_for(image_family=image_family,
                                           provider="tailscale"))
        runcmd.append(["/etc/tailscale/bringup.sh"])
    elif spec.provider == "twingate":
        settings = _resolve_twingate_connector(
            authkey=authkey, twingate_connector=twingate_connector)
        # Validated before anything is written; the bring-up script then
        # stages this file for Twingate's setup script.
        connector_conf = settings.render_connector_conf()
        write_files.append({
            "path": TWINGATE_CONNECTOR_CONF,
            "owner": "root:root",
            "permissions": "0400",
            "content": connector_conf,
        })
        write_files.append({
            "path": "/etc/twingate/bringup.sh",
            "owner": "root:root",
            "permissions": "0700",
            "content": _build_twingate_bringup(),
        })
        runcmd.append(["/etc/twingate/bringup.sh"])
    else:
        err_msg = "Unsupported VPN provider: {!r}".format(spec.provider)
        raise CloudInitRendererError(err_msg)

    rtnval: Dict[str, Any] = {
        "write_files": write_files,
        "runcmd": runcmd,
    }
    return rtnval


def _render_windows_tailscale(*, spec: VPNJoinSpec, authkey: str,
                              rendered_hostname: str) -> str:
    """
        Build the PowerShell command that installs and joins Tailscale.

        :param spec: VPNJoinSpec (provider tailscale).
        :param authkey: Minted auth key.
        :param rendered_hostname: Hostname for the VM.

        :returns: The ``commandToExecute`` string.
    """
    def _ps_quote(value: str) -> str:
        # PowerShell closes a single-quoted literal on the apostrophe and on U+2018, U+2019, U+201A and
        # U+201B alike, so each of them is doubled
        escaped = "".join(ch + ch if ch in POWERSHELL_SINGLE_QUOTE_CHARACTERS else ch for ch in value)
        rtnval = "'{}'".format(escaped)
        return rtnval

    tags = list(spec.advertise_tags) if spec.advertise_tags is not None else []
    routes = list(spec.advertise_routes) if spec.advertise_routes is not None else []
    up_parts = [
        "tailscale up",
        "--auth-key={}".format(_ps_quote(authkey)),
        "--hostname={}".format(_ps_quote(rendered_hostname)),
        "--advertise-tags={}".format(_ps_quote(",".join(tags))),
    ]
    if len(routes) > 0:
        up_parts.append("--advertise-routes={}".format(
            _ps_quote(",".join(routes))))
    if spec.exit_node is True:
        up_parts.append("--advertise-exit-node")

    ps_lines: List[str] = []
    ps_lines.append("$ErrorActionPreference = 'Stop'")
    ps_lines.append(
        "Invoke-WebRequest "
        "https://pkgs.tailscale.com/stable/tailscale-setup.exe "
        "-OutFile tailscale-setup.exe"
    )
    ps_lines.append("./tailscale-setup.exe /quiet")
    ps_lines.append(" ".join(up_parts))
    ps_script = "; ".join(ps_lines)
    rtnval = (
        "powershell -ExecutionPolicy Unrestricted -Command \""
        + ps_script.replace("\"", "\\\"")
        + "\""
    )
    return rtnval


def render_azure_cse(*, spec: VPNJoinSpec, authkey: Optional[str],
                     rendered_hostname: str,
                     image_family: str,
                     twingate_connector: Optional[TwingateConnectorSettings] = None
                     ) -> Dict[str, Any]:
    """
        Render the Azure Custom Script Extension payload.

        :param spec: VPNJoinSpec.
        :param authkey: Minted auth key (Tailscale).
        :param rendered_hostname: Hostname for the VM.
        :param image_family: Image family.
        :param twingate_connector: Connector settings for a Twingate join
                                   (Linux only).

        :returns: A dict with ``settings`` and ``protectedSettings`` keys.
        :raises: CloudInitRendererError
    """
    family = _validate_image_family(image_family=image_family)

    if family == ImageFamily.WINDOWS_SERVER:
        # MYT-396: the Windows branch only knows how to join Tailscale; a
        # Twingate connector (Linux-only) must never be fed to tailscale up.
        if spec.provider != "tailscale":
            err_msg = ("VPN provider {!r} is not supported on Windows guests; "
                       "only tailscale is.").format(spec.provider)
            raise CloudInitRendererError(err_msg)
        if authkey is None or len(authkey) == 0:
            raise CloudInitRendererError(
                "A Tailscale join needs a minted auth key."
            )
        command_to_execute = _render_windows_tailscale(
            spec=spec, authkey=authkey, rendered_hostname=rendered_hostname)
        # The auth key is embedded in commandToExecute. The Azure CSE
        # treats the ``settings`` block as public (visible in plain VM
        # extension settings) and the ``protectedSettings`` block as
        # encrypted; the secret-bearing commandToExecute therefore lives
        # in protectedSettings, never in the public settings block.
        rtnval = {
            "settings": {
                "fileUris": [],
            },
            "protectedSettings": {
                "commandToExecute": command_to_execute,
            },
        }
        return rtnval

    # Linux family — wrap the cloud-init renderer's runcmd as a shell script.
    base = render_cloud_init(spec=spec, authkey=authkey,
                             rendered_hostname=rendered_hostname,
                             image_family=image_family,
                             twingate_connector=twingate_connector)
    shell_lines: List[str] = []
    for write_file in base["write_files"]:
        parent_q = quote_for_shell(
            value=posixpath.dirname(write_file["path"]) or "/")
        path_q = quote_for_shell(value=write_file["path"])
        content_q = quote_for_shell(value=write_file["content"])
        perms_q = quote_for_shell(value=write_file["permissions"])
        shell_lines.append(
            "mkdir -p {}; install -m {} /dev/null {}; printf %s {} > {}".format(
                parent_q, perms_q, path_q, content_q, path_q
            )
        )
    for entry in base["runcmd"]:
        if isinstance(entry, list):
            # MYT-396: keep each argv element one shell word.
            shell_lines.append(shlex.join([str(item) for item in entry]))
        else:
            shell_lines.append(str(entry))

    # The shell script writes the auth-key file content (a secret) inline.
    # Place the secret-bearing commandToExecute in protectedSettings (the
    # Azure-encrypted block) and never in the public ``settings`` block.
    rtnval = {
        "settings": {
            "fileUris": [],
        },
        "protectedSettings": {
            "commandToExecute": "; ".join(shell_lines),
        },
    }
    return rtnval


def render_vsphere_guest_customization(*, spec: VPNJoinSpec,
                                       authkey: Optional[str],
                                       rendered_hostname: str,
                                       image_family: str,
                                       twingate_connector: Optional[
                                           TwingateConnectorSettings] = None
                                       ) -> Dict[str, Any]:
    """
        Render the vSphere VmGuestCustomizationSpec-compatible payload.

        :param spec: VPNJoinSpec.
        :param authkey: Minted auth key.
        :param rendered_hostname: Hostname for the guest.
        :param image_family: Image family.
        :param twingate_connector: Connector settings for a Twingate join.

        :returns: A dict with ``userData`` (Linux) or ``runOnceCommands``
                  (Windows).
        :raises: CloudInitRendererError
    """
    family = _validate_image_family(image_family=image_family)

    if family == ImageFamily.WINDOWS_SERVER:
        cse = render_azure_cse(spec=spec, authkey=authkey,
                               rendered_hostname=rendered_hostname,
                               image_family=image_family,
                               twingate_connector=twingate_connector)
        command_to_execute = cse["protectedSettings"]["commandToExecute"]
        rtnval = {
            "hostname": rendered_hostname,
            "runOnceCommands": [command_to_execute],
        }
        return rtnval

    base = render_cloud_init(spec=spec, authkey=authkey,
                             rendered_hostname=rendered_hostname,
                             image_family=image_family,
                             twingate_connector=twingate_connector)
    rtnval = {
        "hostname": rendered_hostname,
        "userData": base,
    }
    return rtnval
