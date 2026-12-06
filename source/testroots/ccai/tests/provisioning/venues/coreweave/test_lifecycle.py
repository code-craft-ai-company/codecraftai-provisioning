"""
    .. module:: test_lifecycle
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Validate / plan / apply / destroy / inventory tests for
                   :class:`CoreweaveWorkloadProvisioner`.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any

from ccai import testbase


from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)

from ccai.restclient.coreweave.aspectscoreweave import (
    AspectsCoreweave, DEFAULT_COREWEAVE_ASPECTS
)

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.venues.coreweave.coreweaveworkloadprovisioner import (
    CoreweaveWorkloadProvisioner
)
from ccai.provisioning.venues.coreweave.cwerrors import (
    ConfirmationRequiredError, CwKubeconfigError, CwValidationError
)

from ccai.interfaces.vpnjoinspec import VPNJoinSpec

from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesResourceNotFoundError
)
from ccai.interop.kubernetes.workload.deploymentprimitive import (
    DeploymentPrimitive
)

from ccai.provisioning.venues.coreweave.cwmanifestrenderer import (
    RUN_ID_LABEL
)

from ccai.tests.provisioning.venues.coreweave.testsupport import (
    FakeNodePool, MockCoreweaveClient, MockKubernetesClient,
    MockVpnControlPlane, make_gpu_job, make_provisioner, make_service,
    make_slurm_venue, make_spec, make_venue
)


class _RefusingMintCoreweaveClient(MockCoreweaveClient):
    """
        A mock CoreWeave client that records the mint's aspects and then
        refuses the mint, so a lifecycle verb stops before it would need a
        live cluster.
    """

    def mint_kubeconfig(self, *, cluster_id: str,
                        aspects: Any = None) -> Any:
        """
            Record the aspects, then refuse the mint.
        """
        self.mint_aspects.append(aspects)
        raise RuntimeError("kubeconfig mint refused by the test double")


class _RecordingPrimitiveWrapper:
    """
        Wraps a mock primitive and records every applied spec.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.specs = []
        return

    def apply(self, *, spec: Any, namespace: str = "default",
              aspects: Any = None) -> Any:
        self.specs.append(spec)
        rtnval = self._inner.apply(spec=spec, namespace=namespace,
                                   aspects=aspects)
        return rtnval

    def __getattr__(self, name: str) -> Any:
        rtnval = getattr(self._inner, name)
        return rtnval


class _AbsentNamespaces:
    """
        A namespace primitive whose namespace is gone, raising what
        interop-kubernetes 1.3.0 raises for an absent object.
    """

    def get(self, *, name: str, aspects: Any = None) -> Any:
        raise KubernetesResourceNotFoundError(
            "absent", status_code=404, detail="namespaces not found")

    def delete(self, *, name: str, aspects: Any = None) -> None:
        return None


def _unminted_provisioner(*, cw: MockCoreweaveClient
                          ) -> CoreweaveWorkloadProvisioner:
    """
        Build a provisioner with no injected Kubernetes client, so its first
        lifecycle verb mints a kubeconfig.

        :param cw: The mock CoreWeave client.

        :returns: The provisioner.
    """
    rtnval = CoreweaveWorkloadProvisioner(
        venue=make_venue(), coreweave_client=cw,
        spec=make_spec(jobs=[make_gpu_job()]), kubernetes_client=None)
    return rtnval


# ----------------------------------------------------------------------
# validate
# ----------------------------------------------------------------------

def test_validate_happy_path():
    """
        ``validate`` succeeds for a GPU job that resolves to a node pool.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    result = provisioner.validate()
    assert result.ok is True
    return


def test_validate_rejects_unresolvable_accelerator():
    """
        ``validate`` rejects a job whose GPU model has no node pool.
    """
    cw = MockCoreweaveClient(pools=[FakeNodePool(name="a100-pool",
                                                 gpu_model="A100_SXM")])
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   coreweave_client=cw)
    with testbase.raises(CwValidationError):
        provisioner.validate()
    return


def test_validate_rejects_slurm_without_sunk():
    """
        A SLURM venue without ``sub_mode='sunk'`` is rejected loudly.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   venue=make_slurm_venue())
    with testbase.raises(CwValidationError):
        provisioner.validate()
    return


def test_validate_rejects_sunk_until_implemented():
    """
        MYT-077 (D42 P4): ``sub_mode='sunk'`` is rejected at validate until
        interop-kubernetes offers the DaemonSet apply the bundle needs.
    """
    spec = make_spec(jobs=[make_gpu_job()], sub_mode="sunk")
    provisioner = make_provisioner(spec=spec, venue=make_slurm_venue())
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    assert "sunk" in str(caught.exception)
    return


def test_validate_rejects_vpn_joins_until_implemented():
    """
        MYT-407 (D42 P4): ``vpn_joins`` are rejected at validate because no
        sidecar or auth key is wired into the rendered workloads.
    """
    vpn_join = VPNJoinSpec(provider="tailscale",
                           control_plane_credential="ts-cred",
                           hostname_template="trainer")
    spec = make_spec(jobs=[make_gpu_job()], vpn_joins={"trainer": vpn_join})
    provisioner = make_provisioner(spec=spec)
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    assert "trainer" in str(caught.exception)
    return


def test_validate_forwards_coreweave_aspects_to_node_pool_lookup():
    """
        ``validate`` hands the caller's :class:`AspectsCoreweave` to the
        node-pool lookup rather than dropping it.
    """
    rest_aspects = AspectsCoreweave(completion_timeout=5)
    cw = MockCoreweaveClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   coreweave_client=cw)

    provisioner.validate(aspects=rest_aspects)

    assert cw.node_pools.received_aspects == [rest_aspects]
    return


def test_validate_without_coreweave_aspects_uses_client_default():
    """
        ``validate`` called with aspects the CoreWeave client cannot read
        hands the node-pool lookup the client's default aspects.
    """
    cw = MockCoreweaveClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   coreweave_client=cw)

    provisioner.validate(aspects=ProvisioningAspects())
    provisioner.validate()

    received = cw.node_pools.received_aspects
    assert received == [DEFAULT_COREWEAVE_ASPECTS, DEFAULT_COREWEAVE_ASPECTS]
    return


def test_plan_forwards_coreweave_aspects_to_kubeconfig_mint():
    """
        Minting the kubeconfig hands the caller's :class:`AspectsCoreweave`
        to the CoreWeave client rather than dropping it.
    """
    rest_aspects = AspectsCoreweave(completion_timeout=5)
    cw = _RefusingMintCoreweaveClient()
    provisioner = _unminted_provisioner(cw=cw)

    with testbase.raises(CwKubeconfigError):
        provisioner.plan(aspects=rest_aspects)

    assert cw.mint_aspects == [rest_aspects]
    return


def test_plan_without_coreweave_aspects_mints_with_client_default():
    """
        Minting the kubeconfig for aspects the CoreWeave client cannot read
        uses the client's default aspects.
    """
    cw = _RefusingMintCoreweaveClient()
    provisioner = _unminted_provisioner(cw=cw)

    with testbase.raises(CwKubeconfigError):
        provisioner.plan(aspects=ProvisioningAspects())
    with testbase.raises(CwKubeconfigError):
        provisioner.plan()

    assert cw.mint_aspects == [DEFAULT_COREWEAVE_ASPECTS,
                               DEFAULT_COREWEAVE_ASPECTS]
    return


# ----------------------------------------------------------------------
# plan
# ----------------------------------------------------------------------

def test_plan_fresh_emits_creates():
    """
        ``plan`` against an empty cluster emits CREATE intents.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    plan = provisioner.plan()

    intents = [action.intent for action in plan.actions]
    assert PlannedActionIntent.CREATE.value in intents
    return


def test_plan_after_apply_emits_only_skips():
    """
        Re-planning an already-applied spec emits only SKIP actions.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    provisioner.apply()
    plan = provisioner.plan()

    for action in plan.actions:
        assert action.intent == PlannedActionIntent.SKIP.value
    return


# ----------------------------------------------------------------------
# apply
# ----------------------------------------------------------------------

def test_apply_workload_job_creates_k8s_job():
    """
        Applying a :class:`WorkloadJob` realises a Kubernetes Job.
    """
    kube = MockKubernetesClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   kubernetes_client=kube)
    result = provisioner.apply()

    kinds = [resource.kind for resource in result.created]
    assert "Job" in kinds
    assert "Namespace" in kinds
    job_record = kube.jobs.get(name="trainer")
    assert job_record.name == "trainer"
    return


def test_apply_forwards_coreweave_aspects_to_node_pool_lookup():
    """
        ``apply`` hands the caller's :class:`AspectsCoreweave` to the
        node-pool lookup that places its workloads.
    """
    rest_aspects = AspectsCoreweave(completion_timeout=5)
    cw = MockCoreweaveClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   coreweave_client=cw)

    provisioner.apply(aspects=rest_aspects)

    assert cw.node_pools.received_aspects == [rest_aspects]
    return


def test_apply_workload_service_creates_deployment_and_service():
    """
        Applying a :class:`WorkloadService` realises a Deployment + Service.
    """
    provisioner = make_provisioner(
        spec=make_spec(services=[make_service()]))
    result = provisioner.apply()

    kinds = [resource.kind for resource in result.created]
    assert "Deployment" in kinds
    assert "Service" in kinds
    return


def test_apply_is_idempotent():
    """
        Applying the same spec twice yields the same realised resource set.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    first = provisioner.apply()
    second = provisioner.apply()

    first_names = sorted(r.name for r in first.created)
    second_names = sorted(r.name for r in second.created)
    assert first_names == second_names
    return


def test_apply_sunk_sub_mode_creates_nothing():
    """
        MYT-077: ``sub_mode='sunk'`` apply refuses before touching the cluster
        instead of reporting a bundle it never created.
    """
    kube = MockKubernetesClient()
    spec = make_spec(jobs=[make_gpu_job()], sub_mode="sunk")
    provisioner = make_provisioner(spec=spec, venue=make_slurm_venue(),
                                   kubernetes_client=kube)
    with testbase.raises(CwValidationError):
        provisioner.apply()
    assert len(kube._store) == 0
    return


def test_service_selector_matches_deployment_pod_labels():
    """
        MYT-078: the Service selector selects the labels the Deployment's
        pods carry (run-id label plus the interop spec-name label).
    """
    kube = MockKubernetesClient()
    kube.deployments = _RecordingPrimitiveWrapper(kube.deployments)
    kube.services = _RecordingPrimitiveWrapper(kube.services)
    provisioner = make_provisioner(
        spec=make_spec(services=[make_service(name="api")]),
        kubernetes_client=kube)
    provisioner.apply()

    dep_spec = kube.deployments.specs[0]
    svc_spec = kube.services.specs[0]
    pod_labels = DeploymentPrimitive(client=None).managed_labels(
        spec_name=dep_spec.name, extra=dep_spec.labels)
    for key, value in svc_spec.selector.items():
        assert pod_labels.get(key) == value, (key, value, pod_labels)
    return


# ----------------------------------------------------------------------
# destroy
# ----------------------------------------------------------------------

class _Confirm:
    """
        A minimal aspects stand-in carrying ``confirm=True``.
    """
    confirm = True


def test_destroy_removes_workloads():
    """
        ``destroy`` removes the realised Job from the cluster.
    """
    kube = MockKubernetesClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   kubernetes_client=kube)
    provisioner.apply()
    provisioner.destroy(aspects=_Confirm())

    with testbase.raises(KeyError):
        kube.jobs.get(name="trainer")
    return


def test_destroy_without_confirm_raises():
    """
        ``destroy`` with ``aspects.confirm=False`` raises.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    provisioner.apply()

    class _NoConfirm:
        confirm = False

    with testbase.raises(ConfirmationRequiredError):
        provisioner.destroy(aspects=_NoConfirm())
    return


def test_destroy_defaults_to_confirm_false():
    """
        ``destroy`` with no aspects defaults to ``confirm=False`` and
        refuses to tear down — destruction is opt-in.
    """
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]))
    provisioner.apply()

    with testbase.raises(ConfirmationRequiredError):
        provisioner.destroy()
    return


def test_destroy_deregisters_recorded_vpn_devices():
    """
        Regression for PV-H5: ``destroy`` de-registers the device of every
        VPN-joined workload, resolved durably from the control plane by the
        workload-name hostname. (apply refuses vpn_joins since MYT-407, so
        the device stands in for one joined by an earlier release.)
    """
    vpn_join = VPNJoinSpec(provider="tailscale",
                           control_plane_credential="ts-cred",
                           hostname_template="trainer")
    spec = make_spec(jobs=[make_gpu_job()],
                     vpn_joins={"trainer": vpn_join})
    vpn = MockVpnControlPlane()
    provisioner = make_provisioner(spec=spec, vpn_control_plane=vpn)

    # The workload joined the tailnet under its workload-name hostname;
    # register the matching control-plane device so destroy resolves the real
    # device id durably rather than from apply-process state.
    vpn.register_device(device_id="dev-real-1", hostname="trainer")

    provisioner.destroy(aspects=_Confirm())
    assert vpn.deleted_devices == ["dev-real-1"]
    return


class _SpecStub:
    """
        A minimal typed-spec stand-in carrying ``name`` and ``labels``.
    """

    def __init__(self, *, name: str, labels: Any = None) -> None:
        self.name = name
        self.labels = dict(labels) if labels is not None else {}
        return


def test_destroy_sunk_tears_down_the_bundle():
    """
        Regression for PV-H6: a ``sub_mode='sunk'`` destroy tears down every
        manifest in the rendered Sunk bundle through the Kubernetes
        primitives, leaving the cluster clean. The seeded objects carry this
        run's run-id label: destroy deletes only those (MYT-077, D49).
    """
    kube = MockKubernetesClient()
    spec = make_spec(jobs=[make_gpu_job()], sub_mode="sunk")
    provisioner = make_provisioner(spec=spec, venue=make_slurm_venue(),
                                   kubernetes_client=kube)

    # Re-render the bundle and seed the cluster store so destroy has
    # something concrete to tear down.
    from ccai.provisioning.venues.coreweave.cwsunkrenderer import (
        CwSunkRenderer
    )
    bundle = CwSunkRenderer().render(namespace="default",
                                     run_id=spec.run_id,
                                     workload_names=["trainer"])
    seeded = []
    for manifest in bundle:
        kind = manifest["kind"]
        name = manifest["metadata"]["name"]
        primitive = {"StatefulSet": kube.statefulsets,
                     "Deployment": kube.deployments,
                     "DaemonSet": kube.daemonsets}.get(kind, None)
        if primitive is not None:
            primitive.apply(spec=_SpecStub(
                name=name, labels={RUN_ID_LABEL: spec.run_id}),
                namespace="default")
            seeded.append((primitive, name))
    assert len(seeded) > 0

    provisioner.destroy(aspects=_Confirm())

    for primitive, name in seeded:
        with testbase.raises(KeyError):
            primitive.get(name=name, namespace="default")
    return


def test_destroy_with_absent_namespace_is_idempotent():
    """
        MYT-407: destroy after the namespace is gone does not raise the
        interop's KubernetesResourceNotFoundError.
    """
    kube = MockKubernetesClient()
    kube.namespaces = _AbsentNamespaces()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   kubernetes_client=kube)
    provisioner.destroy(aspects=_Confirm())
    return


def test_destroy_keeps_a_same_named_job_of_another_run():
    """
        MYT-407: destroy deletes a workload only when it carries this run's
        run-id label.
    """
    kube = MockKubernetesClient()
    other = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                             kubernetes_client=kube)
    other.apply()
    foreign = kube.jobs.get(name="trainer")
    foreign.labels[RUN_ID_LABEL] = "another-run"

    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   kubernetes_client=kube)
    provisioner.destroy(aspects=_Confirm())

    assert kube.jobs.get(name="trainer") is foreign
    return


# ----------------------------------------------------------------------
# inventory
# ----------------------------------------------------------------------

def test_inventory_lists_run_labelled_resources():
    """
        ``inventory`` enumerates resources carrying the run-id label.
    """
    provisioner = make_provisioner(
        spec=make_spec(jobs=[make_gpu_job()], services=[make_service()]))
    provisioner.apply()
    inventory = provisioner.inventory()

    kinds = sorted(set(r.kind for r in inventory))
    assert "Job" in kinds
    assert "Deployment" in kinds
    assert "Service" in kinds
    return
