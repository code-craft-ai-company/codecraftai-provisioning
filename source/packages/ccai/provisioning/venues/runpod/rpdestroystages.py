"""
    .. module:: rpdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpDestroyStages — reverses an apply: stop + terminate the
        run's pods, de-register VPN devices, then delete the run's network
        volumes.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, List, Optional

from ccai.provisioning.venues.runpod.rperrors import RpDestroyIncompleteError
from ccai.provisioning.venues.runpod.rpnaming import run_pod_name
from ccai.provisioning.venues.runpod.rpownership import (
    index_run_pods, index_run_volumes
)
from ccai.provisioning.venues.vpncleanup import (
    deregister_devices_by_hostname
)


class RpDestroyStages:
    """
        The destroy-lifecycle stages of the RunPod workload provisioner.

        :meth:`destroy` reverses an apply. Pods owned by the run (matched by
        their exact run-scoped names, see :mod:`rpownership`) are stopped and
        terminated; for a VPN-joined pod the matching Tailscale device is
        de-registered via the ``IVPNControlPlane``; finally the run's Network
        Volumes are deleted. Every delete is attempted even when an earlier
        one fails; the failures are then raised together, so the run is not
        reported destroyed while resources remain.
    """

    def destroy(self, *, spec: Any, client: Any,
                vpn_control_plane: Optional[Any] = None,
                vpn_device_ids: Optional[List[str]] = None,
                aspects: Optional[Any] = None) -> List[str]:
        """
            Stop and terminate the run's pods, de-register VPN devices, then
            delete the run's network volumes.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` used to
                de-register VPN devices.
            :param vpn_device_ids: Deprecated and ignored; VPN device ids are
                now resolved durably from the control plane at destroy time.
            :param aspects: Behaviour control propagated into the VPN
                de-register call.

            :returns: The list of terminated pod ids.

            :raises: :class:`RpDestroyIncompleteError` after the sweep when
                any pod or volume could not be removed.
        """
        failures: List[str] = []

        owned_pods = index_run_pods(spec=spec, pods=client.list_pods())

        terminated: List[str] = []
        for pod in owned_pods.values():
            try:
                client.stop_pod(pod_id=pod.pod_id)
                client.terminate_pod(pod_id=pod.pod_id)
            except Exception as pod_error:
                # SemanticError / ConfigurationError derive from
                # BaseException and are not caught here.
                failures.append("POD {} ({}): {}".format(pod.name, pod.pod_id,
                                                         pod_error))
                continue
            terminated.append(pod.pod_id)

        # De-register VPN devices durably.  Each VPN-joined pod joins the
        # tailnet under a hostname equal to its pod name, recomputable from
        # the spec here (a legacy-named pod matched above joined under its
        # legacy name); the real device ids are then resolved from the control
        # plane.
        vpn_hostnames: List[str] = []
        for workload_name in spec.vpn_joins.keys():
            current = run_pod_name(workload_name=workload_name,
                                   run_id=spec.run_id)
            vpn_hostnames.append(current)
            matched = owned_pods.get(current)
            if matched is not None and matched.name != current:
                vpn_hostnames.append(matched.name)
        deregister_devices_by_hostname(
            vpn_control_plane=vpn_control_plane,
            hostnames=vpn_hostnames, aspects=aspects)

        owned_volumes = index_run_volumes(
            spec=spec, volumes=client.list_network_volumes())
        for volume in owned_volumes.values():
            try:
                client.delete_network_volume(volume_id=volume.volume_id)
            except Exception as volume_error:
                failures.append("NETWORK VOLUME {} ({}): {}".format(
                    volume.name, volume.volume_id, volume_error))

        if len(failures) > 0:
            err_msg_lines = ["The RunPod destroy left resources behind."]
            err_msg_lines.append("RUN: {}".format(spec.run_id))
            for entry in failures:
                err_msg_lines.append(entry)
            err_msg = os.linesep.join(err_msg_lines)
            raise RpDestroyIncompleteError(err_msg)

        rtnval = terminated
        return rtnval


__all__ = ["RpDestroyStages"]
