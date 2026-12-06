"""
    .. module:: rpcontainerstartrenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpContainerStartRenderer — renders a deterministic RunPod
        container start script that brings up userspace-mode Tailscale when a
        workload carries a VPNJoinSpec.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib
import shlex

from typing import Any, List, Optional


# RunPod containers run without NET_ADMIN by default and have no
# /dev/net/tun device, so Tailscale must run in userspace networking mode.
_USERSPACE_FLAG = "--tun=userspace-networking"

# The pod environment variable that carries a VPN-joined pod's Tailscale auth
# key. The start script copies it into a private temp file, unsets it before
# anything else runs, and hands the file to ``tailscale up``, so the key is on
# no command line (neither the pod start command nor a process argv).
TS_AUTHKEY_ENV = "TS_AUTHKEY"


class RpContainerStartRenderer:
    """
        Renders a RunPod container start script.

        RunPod pods are containers, not VMs — there is no cloud-init. The
        bring-up logic is instead a shell script handed to the pod as its
        container start command (the REST v2 ``args``). When a workload carries a
        :class:`VPNJoinSpec` the renderer prepends a userspace-mode Tailscale
        install + ``tailscale up`` block, since RunPod containers lack
        ``NET_ADMIN`` and a TUN device. For the same inputs the rendered
        script is byte-for-byte deterministic.
    """

    def render(self, *, workload: Any, vpn_join: Optional[Any],
               authkey: Optional[str] = None,
               hostname: Optional[str] = None) -> str:
        """
            Render the container start script for a workload.

            :param workload: The :class:`WorkloadJob` / :class:`WorkloadService`.
            :param vpn_join: The :class:`VPNJoinSpec`, or ``None`` when the
                workload does not join a VPN.
            :param authkey: Ignored; kept for compatibility. The auth key is
                delivered in the pod environment variable
                :data:`TS_AUTHKEY_ENV` and never embedded in the script.
            :param hostname: The Tailscale hostname for the pod.

            :returns: The rendered container start script.
        """
        lines: List[str] = ["#!/bin/sh", "set -e"]

        if vpn_join is not None:
            vpn_lines = self._render_tailscale_block(vpn_join=vpn_join,
                                                     authkey=authkey,
                                                     hostname=hostname)
            for entry in vpn_lines:
                lines.append(entry)

        command = getattr(workload, "command", None)
        if command is not None and len(command) > 0:
            lines.append("exec {}".format(shlex.join(command)))
        else:
            lines.append("exec sleep infinity")

        rtnval = "\n".join(lines) + "\n"
        return rtnval

    def _render_tailscale_block(self, *, vpn_join: Any,
                                authkey: Optional[str],
                                hostname: Optional[str]) -> List[str]:
        """
            Render the userspace-mode Tailscale install + bring-up block.

            :param vpn_join: The :class:`VPNJoinSpec`.
            :param authkey: Ignored (see :meth:`render`).
            :param hostname: The Tailscale hostname, or ``None``.

            :returns: The list of script lines.
        """
        effective_hostname = hostname
        if effective_hostname is None:
            effective_hostname = getattr(vpn_join, "hostname_template",
                                         "runpod-pod")

        # Userspace mode is selected by the tailscaled daemon invocation
        # (_USERSPACE_FLAG on the tailscaled line below), not by `tailscale
        # up`; and `tailscale up` has no --ephemeral flag — ephemerality is a
        # property of the minted auth key.  Passing either aborts the set -e
        # start script before the workload exec, so the pod never runs.
        up_args = ["tailscale", "up",
                   "--hostname={}".format(effective_hostname)]

        advertise_tags = getattr(vpn_join, "advertise_tags", None)
        if advertise_tags is not None and len(advertise_tags) > 0:
            up_args.append("--advertise-tags={}".format(
                ",".join(advertise_tags)))

        advertise_routes = getattr(vpn_join, "advertise_routes", None)
        if advertise_routes is not None and len(advertise_routes) > 0:
            up_args.append("--advertise-routes={}".format(
                ",".join(advertise_routes)))

        # The key file reference is expanded by the shell, so it is appended
        # unquoted-by-shlex with its own double quotes.
        up_line = "{} --auth-key=\"file:$ts_authkey_file\"".format(
            shlex.join(up_args))

        lines = [
            "curl -fsSL https://tailscale.com/install.sh | sh",
            "tailscaled {} --state=mem: &".format(_USERSPACE_FLAG),
            # mktemp creates the file 0600; the variable is unset before the
            # workload runs, so the workload never sees the key.
            "ts_authkey_file=\"$(mktemp)\"",
            "printf '%s' \"${{{}}}\" > \"$ts_authkey_file\"".format(
                TS_AUTHKEY_ENV),
            "unset {}".format(TS_AUTHKEY_ENV),
            up_line,
            "rm -f \"$ts_authkey_file\"",
        ]
        rtnval = lines
        return rtnval

    def content_hash(self, *, script: str) -> str:
        """
            Return the SHA-256 hex digest of a rendered start script.

            :param script: The rendered start script.

            :returns: The hex digest string.
        """
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
        rtnval = digest
        return rtnval


__all__ = ["RpContainerStartRenderer", "TS_AUTHKEY_ENV"]
