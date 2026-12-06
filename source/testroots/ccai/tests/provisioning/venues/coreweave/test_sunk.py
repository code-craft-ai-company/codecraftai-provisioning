"""
    .. module:: test_sunk
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Tests of the CoreWeave ``sub_mode='sunk'`` destroy
                   ownership check, plan and inventory, and of the dormant
                   typed-spec apply (``_apply_sunk``, refused by ``apply``
                   until the renderer and Slurm job submission are real,
                   D49) through the interop-kubernetes 1.4.0 StatefulSet /
                   Deployment / DaemonSet primitives (MYT-077, W10).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai import testbase

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes
from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesConflictError
)
from ccai.interop.kubernetes.specs.workloadspecs import (
    DaemonSetSpec, DeploymentSpec, StatefulSetSpec
)

from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.venues.coreweave.cwerrors import CwValidationError
from ccai.provisioning.venues.coreweave.cwmanifestrenderer import (
    RUN_ID_LABEL
)
from ccai.provisioning.venues.coreweave.cwsunkrenderer import CwSunkRenderer

from ccai.tests.provisioning.venues.coreweave.testsupport import (
    MockKubernetesClient, make_gpu_job, make_provisioner, make_slurm_venue,
    make_spec
)


_SUNK_OBJECTS = [("StatefulSet", "sunk-mysql"),
                 ("Deployment", "sunk-slurmctld"),
                 ("DaemonSet", "sunk-slurmd")]


class _Confirm:
    """
        A minimal aspects stand-in carrying ``confirm=True``.
    """
    confirm = True


class _LabelledSpec:
    """
        A typed-spec stand-in carrying ``name`` and ``labels``.
    """

    def __init__(self, *, name: str, labels: Dict[str, str]) -> None:
        self.name = name
        self.labels = dict(labels)
        return


class _RecordingPrimitive:
    """
        Wraps a mock primitive and records every apply call.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.applied: List[Any] = []
        return

    def apply(self, *, spec: Any, namespace: str = "default",
              aspects: Any = None) -> Any:
        self.applied.append((spec, namespace, aspects))
        rtnval = self._inner.apply(spec=spec, namespace=namespace,
                                   aspects=aspects)
        return rtnval

    def __getattr__(self, name: str) -> Any:
        rtnval = getattr(self._inner, name)
        return rtnval


class _ConflictingDaemonSets:
    """
        A DaemonSet primitive that refuses to adopt an unmanaged object, as
        interop-kubernetes does.
    """

    def apply(self, *, spec: Any, namespace: str = "default",
              aspects: Any = None) -> Any:
        raise KubernetesConflictError(
            "unmanaged", status_code=409,
            detail="DaemonSet 'sunk-slurmd' is not managed by codecraftai")


def _primitive(*, kube: MockKubernetesClient, kind: str) -> Any:
    """
        Return the mock primitive for a Sunk kind.
    """
    rtnval = {"StatefulSet": kube.statefulsets,
              "Deployment": kube.deployments,
              "DaemonSet": kube.daemonsets}[kind]
    return rtnval


def _sunk_provisioner(*, kube: MockKubernetesClient) -> Any:
    """
        Build a ``sub_mode='sunk'`` provisioner over a mock cluster.
    """
    spec = make_spec(jobs=[make_gpu_job()], sub_mode="sunk")
    rtnval = make_provisioner(spec=spec, venue=make_slurm_venue(),
                              kubernetes_client=kube)
    return rtnval


def _dormant_apply(*, kube: MockKubernetesClient,
                   aspects: Any = None) -> Any:
    """
        Run the dormant Sunk apply (``apply`` itself refuses sunk, D49).
    """
    provisioner = _sunk_provisioner(kube=kube)
    rtnval = provisioner._apply_sunk(kube=kube, namespace="default",
                                     run_id="run-0001", aspects=aspects)
    return rtnval


def _seed(*, kube: MockKubernetesClient, labels: Dict[str, str]) -> None:
    """
        Put the three Sunk objects in the mock cluster with ``labels``.
    """
    for kind, name in _SUNK_OBJECTS:
        _primitive(kube=kube, kind=kind).apply(
            spec=_LabelledSpec(name=name, labels=labels),
            namespace="default")
    return


# ----------------------------------------------------------------------
# validate: refusal (D49)
# ----------------------------------------------------------------------

def test_sunk_refusal_names_what_is_missing():
    """
        The sub_mode='sunk' refusal names the missing pieces: a runnable
        renderer (MySQL root password) and Slurm job submission.
    """
    with testbase.raises(CwValidationError) as caught:
        _sunk_provisioner(kube=MockKubernetesClient()).validate()
    message = str(caught.exception)
    assert "root-password" in message
    assert "Slurm" in message
    assert "DaemonSet" not in message
    return


# ----------------------------------------------------------------------
# destroy: ownership (MYT-077)
# ----------------------------------------------------------------------

def test_destroy_sunk_keeps_same_named_objects_of_another_run():
    """
        destroy leaves a ``sunk-*`` object labelled for another run alone.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={RUN_ID_LABEL: "another-run"})

    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())

    for kind, name in _SUNK_OBJECTS:
        record = _primitive(kube=kube, kind=kind).get(name=name)
        assert record.labels[RUN_ID_LABEL] == "another-run"
    return


def test_destroy_sunk_keeps_unlabelled_objects():
    """
        destroy leaves a ``sunk-*`` object with no run-id label (one the
        operator made) alone, the slurmd DaemonSet included.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={"app": "operator"})

    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())

    for kind, name in _SUNK_OBJECTS:
        record = _primitive(kube=kube, kind=kind).get(name=name)
        assert record.name == name
    return


def test_destroy_sunk_with_nothing_applied_is_idempotent():
    """
        destroy of a bundle that is not there succeeds.
    """
    kube = MockKubernetesClient()
    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())
    assert kube._store == {}
    return


# ----------------------------------------------------------------------
# apply: typed specs
# ----------------------------------------------------------------------

def _applied_specs(*, aspects: Any = None) -> Dict[str, Any]:
    """
        Apply the Sunk bundle and return the typed spec applied per kind.
    """
    kube = MockKubernetesClient()
    kube.statefulsets = _RecordingPrimitive(kube.statefulsets)
    kube.deployments = _RecordingPrimitive(kube.deployments)
    kube.daemonsets = _RecordingPrimitive(kube.daemonsets)
    _dormant_apply(kube=kube, aspects=aspects)

    rtnval = {"StatefulSet": kube.statefulsets.applied,
              "Deployment": kube.deployments.applied,
              "DaemonSet": kube.daemonsets.applied}
    return rtnval


def test_apply_sunk_translates_the_statefulset():
    """
        The MySQL manifest becomes a StatefulSetSpec with its governing
        service name, image, replicas and labels.
    """
    applied = _applied_specs()["StatefulSet"]
    assert len(applied) == 1
    spec, namespace, _ = applied[0]
    assert isinstance(spec, StatefulSetSpec)
    assert (spec.name, spec.service_name, spec.image, spec.replicas) == \
        ("sunk-mysql", "sunk-mysql", CwSunkRenderer.MYSQL_IMAGE, 1)
    assert spec.labels == {RUN_ID_LABEL: "run-0001", "app": "sunk-mysql"}
    assert namespace == "default"
    return


def test_apply_sunk_translates_the_controller_deployment():
    """
        The slurmctld manifest becomes a DeploymentSpec; its annotation
        (read by nothing) is not carried.
    """
    applied = _applied_specs()["Deployment"]
    assert len(applied) == 1
    spec, _, _ = applied[0]
    assert isinstance(spec, DeploymentSpec)
    assert (spec.name, spec.image, spec.replicas) == \
        ("sunk-slurmctld", CwSunkRenderer.SLURM_CONTROLLER_IMAGE, 1)
    assert spec.labels == {RUN_ID_LABEL: "run-0001",
                           "app": "sunk-slurmctld"}
    assert hasattr(spec, "annotations") is False
    return


def test_apply_sunk_translates_the_slurmd_daemonset():
    """
        The slurmd manifest becomes a DaemonSetSpec.
    """
    applied = _applied_specs()["DaemonSet"]
    assert len(applied) == 1
    spec, _, _ = applied[0]
    assert isinstance(spec, DaemonSetSpec)
    assert (spec.name, spec.image) == ("sunk-slurmd",
                                       CwSunkRenderer.SLURMD_IMAGE)
    assert spec.labels == {RUN_ID_LABEL: "run-0001", "app": "sunk-slurmd"}
    assert spec.node_selector == {}
    return


def test_apply_sunk_forwards_kubernetes_aspects():
    """
        An AspectsKubernetes passed to apply reaches every primitive call.
    """
    kube_aspects = AspectsKubernetes(completion_timeout=5)
    applied = _applied_specs(aspects=kube_aspects)
    for kind in ("StatefulSet", "Deployment", "DaemonSet"):
        assert [entry[2] for entry in applied[kind]] == [kube_aspects]
    return


def test_apply_sunk_waits_for_ready_with_kubernetes_aspects():
    """
        With AspectsKubernetes apply waits for the StatefulSet and the
        DaemonSet (the Deployment primitive has no waiter).
    """
    kube_aspects = AspectsKubernetes(completion_timeout=5)
    kube = MockKubernetesClient()
    _dormant_apply(kube=kube, aspects=kube_aspects)

    assert kube.statefulsets.waits == [("sunk-mysql", "default",
                                        kube_aspects)]
    assert kube.daemonsets.waits == [("sunk-slurmd", "default",
                                      kube_aspects)]
    return


def test_apply_sunk_without_kubernetes_aspects_does_not_wait():
    """
        Without AspectsKubernetes the Sunk apply does not wait, as the Job
        and Deployment path does not.
    """
    kube = MockKubernetesClient()
    _dormant_apply(kube=kube)

    assert kube.statefulsets.waits == []
    assert kube.daemonsets.waits == []
    return


def test_apply_sunk_does_not_adopt_an_unmanaged_daemonset():
    """
        The interop's refusal to adopt an unmanaged same-named DaemonSet
        propagates; apply does not report the bundle as created.
    """
    kube = MockKubernetesClient()
    kube.daemonsets = _ConflictingDaemonSets()
    with testbase.raises(KubernetesConflictError):
        _dormant_apply(kube=kube)
    return


# ----------------------------------------------------------------------
# plan / inventory
# ----------------------------------------------------------------------

def test_plan_sunk_fresh_emits_creates():
    """
        plan against an empty cluster plans a CREATE for each Sunk object.
    """
    plan = _sunk_provisioner(kube=MockKubernetesClient()).plan()
    sunk = [(a.resource_kind, a.resource_name, a.intent)
            for a in plan.actions if a.resource_kind != "Namespace"]
    assert sorted(sunk) == sorted(
        (kind, name, PlannedActionIntent.CREATE.value)
        for kind, name in _SUNK_OBJECTS)
    return


def test_plan_sunk_after_apply_emits_only_skips():
    """
        Re-planning an applied Sunk bundle emits SKIP for each Sunk object.
    """
    kube = MockKubernetesClient()
    _dormant_apply(kube=kube)
    plan = _sunk_provisioner(kube=kube).plan()

    # The dormant apply creates no namespace; only the Sunk objects count.
    sunk = [a for a in plan.actions if a.resource_kind != "Namespace"]
    assert len(sunk) == len(_SUNK_OBJECTS)
    for action in sunk:
        assert action.intent == PlannedActionIntent.SKIP.value
    return


def test_inventory_lists_the_sunk_bundle():
    """
        inventory lists the run-labelled StatefulSet and DaemonSet as well
        as the Deployment.
    """
    kube = MockKubernetesClient()
    _dormant_apply(kube=kube)
    inventory = _sunk_provisioner(kube=kube).inventory()

    listed = sorted((r.kind, r.name) for r in inventory)
    assert listed == sorted(_SUNK_OBJECTS)
    return


def test_inventory_skips_another_runs_daemonset():
    """
        inventory lists only objects carrying this run's run-id label.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={RUN_ID_LABEL: "another-run"})
    inventory = _sunk_provisioner(kube=kube).inventory()
    assert inventory == []
    return
