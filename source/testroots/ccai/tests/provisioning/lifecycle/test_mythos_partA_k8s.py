"""
    .. module:: test_mythos_partA_k8s
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A Kubernetes workload
        fixes (MYT-073, MYT-397).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase  # noqa: F401  (testbase collects this module)


from typing import Any, Dict, List, Optional

from ccai.interfaces.workloadvenuekind import WorkloadVenueKind
from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesResourceNotFoundError
)
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.model.workload.kubernetesworkloadprovisioner import (
    KubernetesWorkloadProvisioner
)
from ccai.provisioning.model.workload.workloadspec import WorkloadSpec
from ccai.provisioning.model.workload.workloadvenue import WorkloadVenue


class _Info:
    """
        Object info with a name and labels.
    """

    def __init__(self, name: str,
                 labels: Optional[Dict[str, str]] = None) -> None:
        self.name = name
        self.labels = labels if labels is not None else {}
        return


class _Primitive:
    """
        Behaves like the interop primitives: a 404 raises
        KubernetesResourceNotFoundError.
    """

    def __init__(self, store: Dict[str, _Info], kind: str) -> None:
        self._store = store
        self._kind = kind
        self.deleted: List[str] = []
        return

    def get(self, *, name: str, namespace: str = "default",
            aspects: Any = None) -> _Info:
        key = "{}/{}".format(self._kind, name)
        if key not in self._store:
            raise KubernetesResourceNotFoundError(
                "{} {} not found".format(self._kind, name),
                status_code=404, detail="NotFound")
        rtnval = self._store[key]
        return rtnval

    def apply(self, *, spec: Any, namespace: str = "default",
              aspects: Any = None) -> _Info:
        info = _Info(spec.name, dict(getattr(spec, "labels", {}) or {}))
        self._store["{}/{}".format(self._kind, spec.name)] = info
        return info

    def delete(self, *, name: str, namespace: str = "default",
               aspects: Any = None) -> None:
        self.deleted.append(name)
        self._store.pop("{}/{}".format(self._kind, name), None)
        return

    def list(self, *, namespace: str = "default",
             label_selector: Optional[str] = None,
             aspects: Any = None) -> List[_Info]:
        return []


class _NamespacePrimitive(_Primitive):
    """
        Cluster-scoped namespaces.
    """

    def get(self, *, name: str, aspects: Any = None) -> _Info:
        rtnval = super().get(name=name)
        return rtnval

    def apply(self, *, spec: Any, aspects: Any = None) -> _Info:
        rtnval = super().apply(spec=spec)
        return rtnval

    def delete(self, *, name: str, aspects: Any = None) -> None:
        super().delete(name=name)
        return


class _Kube:
    """
        Minimal Kubernetes client.
    """

    def __init__(self) -> None:
        self.store: Dict[str, _Info] = {}
        self.jobs = _Primitive(self.store, "Job")
        self.deployments = _Primitive(self.store, "Deployment")
        self.services = _Primitive(self.store, "Service")
        self.namespaces = _NamespacePrimitive(self.store, "Namespace")
        return


def _k8s(kube: _Kube, namespace: str) -> KubernetesWorkloadProvisioner:
    venue = WorkloadVenue(name="prod-k8s", kind=WorkloadVenueKind.KUBERNETES,
                          credential_ref="kube-token")
    rtnval = KubernetesWorkloadProvisioner(
        venue=venue, kubernetes_client=kube,
        spec=WorkloadSpec(run_id="r1", namespace=namespace))
    return rtnval


def test_plan_reports_create_for_an_absent_namespace() -> None:
    """
        MYT-073: "not found" maps to a CREATE action instead of failing.
    """
    plan = _k8s(_Kube(), "ml-r1").plan(aspects=None)
    assert len(plan.actions) > 0
    return


def test_destroy_never_deletes_a_foreign_namespace() -> None:
    """
        MYT-397: a pre-existing namespace is neither relabelled nor deleted.
    """
    kube = _Kube()
    kube.store["Namespace/ml-team"] = _Info("ml-team", {"team": "ml"})
    provisioner = _k8s(kube, "ml-team")
    provisioner.apply(aspects=ProvisioningAspects(runid="r1"))
    provisioner.destroy(aspects=ProvisioningAspects(confirm=True))
    assert "ml-team" not in kube.namespaces.deleted
    assert kube.store["Namespace/ml-team"].labels == {"team": "ml"}
    return


def test_destroy_deletes_the_namespace_the_run_created() -> None:
    """
        MYT-397: the run's own namespace is still cleaned up.
    """
    kube = _Kube()
    provisioner = _k8s(kube, "ml-r1")
    provisioner.apply(aspects=ProvisioningAspects(runid="r1"))
    provisioner.destroy(aspects=ProvisioningAspects(confirm=True))
    assert kube.namespaces.deleted == ["ml-r1"]
    return
