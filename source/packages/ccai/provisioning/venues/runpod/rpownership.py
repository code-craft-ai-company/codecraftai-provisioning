"""
    .. module:: rpownership
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Decides which live RunPod pods and network volumes belong to a
        run, by exact spec-derived names rather than a bare name suffix.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai.provisioning.venues.runpod.rpnaming import (
    pod_name, run_pod_name, run_volume_name
)
from ccai.provisioning.venues.runpod.rpsidecartag import RpSidecarTag


def index_run_pods(*, spec: Any, pods: List[Any]) -> Dict[str, Any]:
    """
        Map each declared workload's run-scoped pod name to its live pod.

        A pod belongs to the run when its name is the workload's run-scoped
        name (:func:`run_pod_name`). A pod applied by an earlier release
        carries the legacy ``<workload>-<run-id[:8]>`` name, which runs with
        a shared run-id prefix also produce; such a pod is matched only when
        its id is recorded in this run's sidecar (the run-id marker those
        releases wrote at apply).

        :param spec: The :class:`RunpodWorkloadSpec`.
        :param pods: The live pod records.

        :returns: A ``run-scoped pod name -> pod`` dictionary.
    """
    by_name: Dict[str, List[Any]] = {}
    for pod in pods:
        by_name.setdefault(pod.name, []).append(pod)

    recorded_ids = None

    rtnval: Dict[str, Any] = {}
    all_workloads = list(spec.jobs) + list(spec.services)
    for workload in all_workloads:
        current = run_pod_name(workload_name=workload.name,
                               run_id=spec.run_id)
        candidates = by_name.get(current, [])
        if len(candidates) > 0:
            rtnval[current] = candidates[0]
            continue

        legacy = pod_name(workload_name=workload.name,
                          run_id_short=spec.run_id_short)
        legacy_candidates = by_name.get(legacy, [])
        if len(legacy_candidates) == 0:
            continue

        if recorded_ids is None:
            recorded_ids = set(RpSidecarTag(runid=spec.run_id).all_pod_ids())
        for candidate in legacy_candidates:
            if candidate.pod_id in recorded_ids:
                rtnval[current] = candidate
                break

    return rtnval


def index_run_volumes(*, spec: Any, volumes: List[Any]) -> Dict[str, Any]:
    """
        Map each declared (non-adopted) network volume's run-scoped name to
        its live volume.

        Volumes adopted through ``existing_id`` are never owned by the run.
        Legacy ``<volume>-<run-id[:8]>`` volumes carry no run-id marker, so
        they are not matched (they could belong to another run sharing the
        prefix).

        :param spec: The :class:`RunpodWorkloadSpec`.
        :param volumes: The live network-volume records.

        :returns: A ``run-scoped volume name -> volume`` dictionary.
    """
    wanted: Dict[str, bool] = {}
    for volume_request in spec.network_volumes:
        if volume_request.get("existing_id") is not None:
            continue
        base = volume_request.get("name", "volume")
        wanted[run_volume_name(volume_name_base=base,
                               run_id=spec.run_id)] = True

    rtnval: Dict[str, Any] = {}
    for volume in volumes:
        if volume.name in wanted and volume.name not in rtnval:
            rtnval[volume.name] = volume

    return rtnval


__all__ = ["index_run_pods", "index_run_volumes"]
