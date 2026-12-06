"""
    .. module:: rpplanbuilder
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpPlanBuilder — diffs a RunpodWorkloadSpec against the live
        RunPod account and emits a ProvisioningPlan.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.plannedaction import PlannedAction
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan

from ccai.provisioning.venues.runpod.rpnaming import (
    run_pod_name, run_volume_name
)
from ccai.provisioning.venues.runpod.rpownership import (
    index_run_pods, index_run_volumes
)
from ccai.provisioning.venues.runpod.rpresolver import RpResolver


class RpPlanBuilder:
    """
        Builds a :class:`ProvisioningPlan` for a :class:`RunpodWorkloadSpec`.

        Every Pod and Network Volume is keyed by its run-scoped
        ``<name>-<run-suffix>`` name (:mod:`rpnaming`). A resource that is
        absent yields CREATE; a resource present with a matching GPU type and template
        yields SKIP; a resource present with a drifted GPU type yields
        UPDATE (RunPod cannot mutate a pod in place, so an UPDATE is realised
        by the apply stage as a terminate-and-recreate).
    """

    def __init__(self, *, resolver: Optional[RpResolver] = None) -> None:
        """
            Construct an :class:`RpPlanBuilder`.

            :param resolver: Optional :class:`RpResolver`; a default instance
                is created when omitted.

            :returns: ``None``.
        """
        self._resolver = resolver if resolver is not None else RpResolver()
        return

    def plan(self, *, spec: Any, client: Any) -> ProvisioningPlan:
        """
            Build the provisioning plan.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client (or a mock).

            :returns: A :class:`ProvisioningPlan`.
        """
        existing_pods = self._index_pods(spec=spec, client=client)
        existing_volumes = self._index_volumes(spec=spec, client=client)

        actions: List[PlannedAction] = []

        for volume_request in spec.network_volumes:
            base = volume_request.get("name", "volume")
            name = run_volume_name(volume_name_base=base, run_id=spec.run_id)
            intent = PlannedActionIntent.SKIP
            existing_id = volume_request.get("existing_id")
            if existing_id is not None:
                # An adopted volume is attached, never created.
                name = existing_id
            elif name not in existing_volumes:
                intent = PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=intent,
                                         resource_kind="NetworkVolume",
                                         resource_name=name))

        all_workloads = list(spec.jobs) + list(spec.services)
        for workload in all_workloads:
            name = run_pod_name(workload_name=workload.name,
                                run_id=spec.run_id)
            intent = self._pod_intent(workload=workload, name=name,
                                      existing_pods=existing_pods)
            actions.append(PlannedAction(intent=intent, resource_kind="Pod",
                                         resource_name=name))

        rtnval = ProvisioningPlan(actions=actions)
        return rtnval

    def _pod_intent(self, *, workload: Any, name: str,
                    existing_pods: Dict[str, Any]) -> PlannedActionIntent:
        """
            Decide the planned intent for a single pod.

            :param workload: The workload backing the pod.
            :param name: The composed pod name.
            :param existing_pods: The pod index keyed by name.

            :returns: The :class:`PlannedActionIntent`.
        """
        existing = existing_pods.get(name)
        if existing is None:
            rtnval = PlannedActionIntent.CREATE
            return rtnval

        desired_gpu = self._resolver.gpu_type_for_workload(workload=workload)
        live_gpu = getattr(existing, "gpu_type_id", "")
        if desired_gpu is not None and desired_gpu != live_gpu:
            rtnval = PlannedActionIntent.UPDATE
            return rtnval

        rtnval = PlannedActionIntent.SKIP
        return rtnval

    def _index_pods(self, *, spec: Any, client: Any) -> Dict[str, Any]:
        """
            Index the live RunPod pods owned by the run.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.

            :returns: A dictionary mapping run-scoped pod name to pod record.
        """
        rtnval = index_run_pods(spec=spec, pods=client.list_pods())
        return rtnval

    def _index_volumes(self, *, spec: Any, client: Any) -> Dict[str, Any]:
        """
            Index the live RunPod network volumes owned by the run.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.

            :returns: A dictionary mapping volume name to volume record.
        """
        rtnval = index_run_volumes(spec=spec,
                                   volumes=client.list_network_volumes())
        return rtnval


__all__ = ["RpPlanBuilder"]
