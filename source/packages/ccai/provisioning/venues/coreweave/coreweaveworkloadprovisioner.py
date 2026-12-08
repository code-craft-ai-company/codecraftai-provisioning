"""
    .. module:: coreweaveworkloadprovisioner
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: CoreweaveWorkloadProvisioner — concrete WorkloadProvisioner
        for the CoreWeave Kubernetes Service (CKS) venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import logging
import os
import time

from typing import Any, Dict, List, Optional

from ccai.aspects.aspects import Aspects

from ccai.restclient.coreweave.aspectscoreweave import (
    AspectsCoreweave, DEFAULT_COREWEAVE_ASPECTS
)
from ccai.restclient.coreweave.coreweaveclient import CoreweaveClient
from ccai.provisioning.venuedrivers import require_venue_driver

require_venue_driver(venue="coreweave", driver_module="ccai.interop.kubernetes",
                     driver_distribution="codecraftai-interop-kubernetes")

from ccai.interop.kubernetes.aspectskubernetes import (
    AspectsKubernetes, DEFAULT_KUBERNETES_ASPECTS
)
from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesResourceNotFoundError
)
from ccai.interop.kubernetes.kubernetesclient import KubernetesClient
from ccai.interop.kubernetes.specs.workloadspec import WorkloadSpec
from ccai.interop.kubernetes.specs.workloadspecs import (
    DaemonSetSpec, DeploymentSpec, NamespaceSpec, StatefulSetSpec
)

from ccai.provisioning.model.cloud.plannedaction import PlannedAction
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan
from ccai.provisioning.model.cloud.provisioningresult import (
    ProvisioningResult
)
from ccai.provisioning.model.cloud.validationresult import ValidationResult
from ccai.provisioning.model.workload.workloadprovisioner import (
    WorkloadProvisioner
)
from ccai.provisioning.model.workload.workloadvenue import WorkloadVenue
from ccai.interfaces.workloadvenuekind import (
    WorkloadVenueKind
)

from ccai.provisioning.venues.coreweave.coreweaveworkloadspec import (
    CoreweaveWorkloadSpec
)
from ccai.provisioning.venues.coreweave.cwerrors import (
    ConfirmationRequiredError, CwConflictError, CwKubeconfigError,
    CwSlurmSubmitError, CwSunkClusterError, CwSunkTimeoutError,
    CwValidationError
)
from ccai.provisioning.venues.coreweave.cwlabeltranslator import (
    CwLabelTranslator
)
from ccai.provisioning.venues.coreweave.cwmanifestrenderer import (
    CwManifestRenderer, RUN_ID_LABEL
)
from ccai.provisioning.venues.coreweave.cwnodepoolselector import (
    CwNodePoolSelector
)
from ccai.provisioning.venues.coreweave.cwslurmrest import (
    SlurmRestClient, job_comment, job_states, mint_slurm_jwt
)
from ccai.provisioning.venues.coreweave.cwsunkkubeapi import CwSunkKubeApi
from ccai.provisioning.venues.coreweave.cwsunkrenderer import (
    CwSunkRenderer, SLURM_JOB_COMMENT_PREFIX, scim_secret_name
)
from ccai.provisioning.venues.coreweave.cwvpnsidecar import CwVpnSidecar
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import (
    deregister_devices_by_hostname
)


# WorkloadVenue kinds that, absent the Sunk sub-mode, the CoreWeave venue
# does not implement in v1.
_SCHEDULER_KINDS = frozenset({WorkloadVenueKind.SLURM.value,
                              WorkloadVenueKind.RAY.value,
                              WorkloadVenueKind.NOMAD.value})

# The KubernetesClient primitive attribute that applies, reads and deletes
# each kind of the rendered Sunk bundle.
_SUNK_PRIMITIVES = {"StatefulSet": "statefulsets",
                    "Deployment": "deployments",
                    "DaemonSet": "daemonsets"}

# The Sunk kinds whose primitive offers ``wait_for_ready`` (interop-kubernetes
# 1.4.0 has no Deployment waiter).
_SUNK_WAITABLE_KINDS = frozenset({"StatefulSet", "DaemonSet"})

# The aspects the SUNK sub-mode waits and calls with when the caller passes
# no AspectsKubernetes (D31: the package default, overridable). A new SUNK
# Self-Service cluster "can take up to around 40 minutes to become ready"
# (SUNK Self-Service cluster lifecycle and reconciliation), so the default
# completion_timeout is an hour, polled every 30 seconds; single attempts.
DEFAULT_SUNK_ASPECTS = AspectsKubernetes(completion_timeout=3600.0,
                                         completion_interval=30.0)

# The key SUNK reads the JWT signing key from (slurm parameter reference,
# ``jwt.existingSecret``: "a non-empty JWT signing key under jwt.key").
_JWT_SECRET_KEY = "jwt.key"

# The run's Slurm job record: a run-labelled ConfigMap holding
# {"run_id": ..., "jobs": {job name: Slurm job id}} under one key, so a
# re-apply never submits a recorded job again (slurmctld forgets finished
# jobs after MinJobAge, 300 s by default per the Slurm documentation).
_JOB_RECORD_SUFFIX = "-ccai-slurm-jobs"
_JOB_RECORD_KEY = "jobs.json"

logger = logging.getLogger(__name__)


def _first_accelerator(workload: Any) -> Optional[Any]:
    """
        Return the first accelerator carried by a workload, or ``None``.

        :param workload: A :class:`WorkloadJob` / :class:`WorkloadService`.

        :returns: The first accelerator spec, or ``None``.
    """
    accelerators = getattr(workload, "accelerators", None)
    if accelerators is None:
        rtnval = None
        return rtnval
    if len(accelerators) == 0:
        rtnval = None
        return rtnval
    rtnval = accelerators[0]
    return rtnval


def _get_or_none(*, getter: Any) -> Optional[Any]:
    """
        Issue a Kubernetes ``get`` and map an absent resource to ``None``.

        interop-kubernetes raises :class:`KubernetesResourceNotFoundError` for
        an absent object (older releases and the test doubles raise
        ``KeyError``); any other failure propagates.

        :param getter: A zero-argument callable issuing the ``get``.

        :returns: The resource info, or ``None`` when it does not exist.
    """
    try:
        rtnval = getter()
    except (KubernetesResourceNotFoundError, KeyError):
        rtnval = None
    return rtnval


def _owned_by_run(*, info: Any, run_id: str) -> bool:
    """
        Report whether a Kubernetes resource carries this run's run-id label.

        :param info: The resource info returned by a primitive ``get``.
        :param run_id: The ccai run identifier.

        :returns: ``True`` when the resource's labels name ``run_id``.
    """
    labels = getattr(info, "labels", None)
    if labels is None:
        rtnval = False
        return rtnval
    rtnval = labels.get(RUN_ID_LABEL, None) == run_id
    return rtnval


def _sunk_typed_spec(*, manifest: Dict[str, Any]) -> WorkloadSpec:
    """
        Translate one rendered Sunk manifest to the typed spec its
        interop-kubernetes primitive applies.

        The typed specs cannot carry everything a raw manifest can, so the
        applied object differs from the rendered manifest in three ways:

        - the container is named after the resource (``sunk-slurmd``, not
          ``slurmd``);
        - the pod selector is the primitive's ``ccai/managed`` +
          ``ccai/spec-name`` labels; the rendered labels (run id and
          ``app``) still go on the resource and the pod template;
        - ``metadata.annotations`` are dropped. The only one rendered is
          the controller's ``codecraftai-sunk-workloads`` workload-name list,
          which nothing reads.

        :param manifest: A manifest dict from :class:`CwSunkRenderer`.

        :returns: A :class:`StatefulSetSpec`, :class:`DeploymentSpec` or
            :class:`DaemonSetSpec`.

        :raises: :class:`CwValidationError` for a kind the venue cannot
            apply.
    """
    kind = manifest["kind"]
    metadata = manifest["metadata"]
    workload = manifest["spec"]
    pod_spec = workload["template"]["spec"]

    name = metadata["name"]
    image = pod_spec["containers"][0]["image"]
    labels = dict(metadata.get("labels", {}))
    node_selector = dict(pod_spec.get("nodeSelector", {}))

    if kind == "StatefulSet":
        rtnval: WorkloadSpec = StatefulSetSpec(
            name=name, image=image, service_name=workload["serviceName"],
            replicas=workload.get("replicas", 1), labels=labels,
            node_selector=node_selector)
    elif kind == "Deployment":
        rtnval = DeploymentSpec(name=name, image=image,
                                replicas=workload.get("replicas", 1),
                                labels=labels, node_selector=node_selector)
    elif kind == "DaemonSet":
        rtnval = DaemonSetSpec(name=name, image=image, labels=labels,
                               node_selector=node_selector)
    else:
        err_msg_lines = ["The Sunk bundle holds a kind the CoreWeave venue "
                         "cannot apply."]
        err_msg_lines.append("KIND: {}".format(kind))
        err_msg_lines.append("NAME: {}".format(name))
        err_msg = os.linesep.join(err_msg_lines)
        raise CwValidationError(err_msg)

    return rtnval


def _kubernetes_aspects(aspects: Any) -> AspectsKubernetes:
    """
        Pick the aspects to hand an interop-kubernetes primitive call.

        :param aspects: The aspects the lifecycle verb was called with.

        :returns: ``aspects`` when it is an :class:`AspectsKubernetes`,
            otherwise :data:`DEFAULT_KUBERNETES_ASPECTS`.
    """
    if isinstance(aspects, AspectsKubernetes) is True:
        rtnval = aspects
        return rtnval

    rtnval = DEFAULT_KUBERNETES_ASPECTS
    return rtnval


def _sunk_aspects(aspects: Any) -> AspectsKubernetes:
    """
        Pick the aspects the SUNK sub-mode calls and waits with.

        :param aspects: The aspects the lifecycle verb was called with.

        :returns: ``aspects`` when it is an :class:`AspectsKubernetes`,
            otherwise :data:`DEFAULT_SUNK_ASPECTS`.
    """
    if isinstance(aspects, AspectsKubernetes) is True:
        rtnval = aspects
        return rtnval

    rtnval = DEFAULT_SUNK_ASPECTS
    return rtnval


def _labels_of(obj: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
        The ``metadata.labels`` of a raw object (or of bare metadata).

        :param obj: An object dict, a metadata dict, or ``None``.

        :returns: The labels (empty when there are none).
    """
    if obj is None:
        rtnval: Dict[str, Any] = {}
        return rtnval
    metadata = obj.get("metadata", obj)
    labels = metadata.get("labels", None) if isinstance(metadata, dict) \
        else None
    rtnval = dict(labels) if isinstance(labels, dict) else {}
    return rtnval


def _conditions_of(obj: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
        The ``status.conditions`` of a SunkCluster, keyed by type.

        :param obj: The SunkCluster object.

        :returns: ``type -> condition``.
    """
    status = obj.get("status", None) or {}
    rtnval: Dict[str, Dict[str, Any]] = {}
    for condition in status.get("conditions", None) or []:
        if isinstance(condition, dict) and "type" in condition:
            rtnval[str(condition["type"])] = condition
    return rtnval


def _is_deleting(obj: Optional[Dict[str, Any]]) -> bool:
    """
        Report whether an object is being deleted (``deletionTimestamp``).

        :param obj: The object, or ``None``.

        :returns: ``True`` when its deletion has started.
    """
    if obj is None:
        rtnval = False
        return rtnval
    metadata = obj.get("metadata", None) or {}
    rtnval = metadata.get("deletionTimestamp", None) is not None
    return rtnval


def _is_ready(obj: Dict[str, Any]) -> bool:
    """
        Report whether a SunkCluster's aggregate ``Ready`` condition is
        ``True`` and it is not being deleted.

        :param obj: The SunkCluster.

        :returns: ``True`` when ready.
    """
    ready = _conditions_of(obj).get("Ready", {})
    rtnval = str(ready.get("status", "")) == "True" \
        and _is_deleting(obj) is False
    return rtnval


def _api_status(error: BaseException) -> int:
    """
        The HTTP status carried by a Kubernetes API error (0 for none).

        :param error: The raised error.

        :returns: The status code.
    """
    status = getattr(error, "status", 0)
    rtnval = status if isinstance(status, int) else 0
    return rtnval


def _coreweave_aspects(aspects: Any) -> AspectsCoreweave:
    """
        Pick the aspects to hand a CoreWeave REST client call.

        The lifecycle verbs accept whatever aspects their caller holds: the
        engine passes :class:`ProvisioningAspects`, and ``None`` is allowed.
        Only an :class:`AspectsCoreweave` carries the REST behaviour fields
        (action pattern, timeouts, allowed error codes) the client's
        transport reads, so one is forwarded as given; anything else yields
        the client's own default rather than an object its transport would
        fail on.

        :param aspects: The aspects the lifecycle verb was called with.

        :returns: The :class:`AspectsCoreweave` for the REST call.
    """
    if isinstance(aspects, AspectsCoreweave) is True:
        rtnval = aspects
        return rtnval

    rtnval = DEFAULT_COREWEAVE_ASPECTS
    return rtnval


class CoreweaveWorkloadProvisioner(WorkloadProvisioner):
    """
        Concrete :class:`WorkloadProvisioner` for the CoreWeave Kubernetes
        Service (CKS) venue.

        Per PLAN §7.6 the venue follows the "mint kubeconfig, then drive
        Kubernetes" auth flow. It composes two interop clients:

        - :class:`CoreweaveClient` — mints a TTL-managed kubeconfig and
          enumerates CoreWeave node pools / accelerator metadata. This client
          never speaks the Kubernetes API.
        - :class:`KubernetesClient` — the actual resource calls. It is built
          from the kubeconfig dict the CoreWeave client mints.

        The five-verb lifecycle (``validate / plan / apply / destroy /
        inventory``) operates over :class:`WorkloadJob`,
        :class:`WorkloadService`, and :class:`WorkloadCluster`, translating
        them to Kubernetes Jobs / Deployments / Services / PVCs through
        :class:`CwManifestRenderer` and the Kubernetes workload primitives.
        ``sub_mode="sunk"`` with :class:`SunkSettings` selects SUNK
        Self-Service (D80): apply creates the run's SCIM token Secret (when
        given) and one ``SunkCluster`` custom resource, waits for its
        ``Ready`` condition, then submits the spec's jobs as Slurm batch
        jobs through slurmrestd with a JWT. Destroy deletes the SunkCluster
        and the Secret when they carry the run's label. ``sub_mode="sunk"``
        without settings is refused at validate and apply.
    """

    VENUE_NAME: str = "coreweave"

    def __init__(self, *, venue: WorkloadVenue,
                 coreweave_client: CoreweaveClient,
                 spec: CoreweaveWorkloadSpec,
                 kubernetes_client: Optional[KubernetesClient] = None,
                 vpn_control_plane: Optional[Any] = None,
                 slurm_rest_session: Optional[Any] = None) -> None:
        """
            Construct a :class:`CoreweaveWorkloadProvisioner`.

            :param venue: The :class:`WorkloadVenue` this provisioner targets.
            :param coreweave_client: The :class:`CoreweaveClient` used to
                mint the kubeconfig and enumerate node pools.
            :param spec: The :class:`CoreweaveWorkloadSpec` resource bundle.
            :param kubernetes_client: Optional pre-built
                :class:`KubernetesClient` (test seam). When ``None`` the
                client is built lazily from a freshly-minted kubeconfig.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` used to
                mint VPN auth keys and de-register devices on destroy.
            :param slurm_rest_session: Optional ``requests.Session``-like
                object slurmrestd calls go through (test seam); by default
                each run uses a new TLS-verifying session.

            :returns: ``None``.
        """
        super().__init__(venue=venue, cloud_provisioner=None)

        self._coreweave_client = coreweave_client
        self._spec = spec
        self._kubernetes_client = kubernetes_client
        self._vpn_control_plane = vpn_control_plane
        self._slurm_rest_session = slurm_rest_session

        self._labels = CwLabelTranslator()
        self._sunk = CwSunkRenderer()
        self._vpn = CwVpnSidecar()
        self._registered_vpn_devices: List[str] = []
        return

    @property
    def spec(self) -> CoreweaveWorkloadSpec:
        """
            The :class:`CoreweaveWorkloadSpec` resource bundle.

            :returns: The spec bundle.
        """
        rtnval = self._spec
        return rtnval

    # ------------------------------------------------------------------
    # Kubeconfig chaining
    # ------------------------------------------------------------------

    def _ensure_kubernetes_client(self, *, aspects: Any) -> KubernetesClient:
        """
            Ensure a usable :class:`KubernetesClient`.

            When no client was injected, a fresh kubeconfig is minted via the
            CoreWeave client and a :class:`KubernetesClient` is built from the
            kubeconfig dict. The kubeconfig is re-minted whenever this method
            finds no cached client.

            :param aspects: Behaviour control. An :class:`AspectsCoreweave`
                is propagated into the CoreWeave kubeconfig mint; anything
                else mints with the client's default aspects.

            :returns: A :class:`KubernetesClient` bound to the target
                cluster.

            :raises: :class:`CwKubeconfigError` when the kubeconfig cannot be
                minted.
        """
        if self._kubernetes_client is not None:
            rtnval = self._kubernetes_client
            return rtnval

        rest_aspects = _coreweave_aspects(aspects)
        try:
            kubeconfig = self._coreweave_client.mint_kubeconfig(
                cluster_id=self._spec.cluster_id, aspects=rest_aspects)
        except Exception as mint_error:
            err_msg_lines = ["Failed to mint a CoreWeave kubeconfig."]
            err_msg_lines.append("CLUSTER: {}".format(self._spec.cluster_id))
            err_msg_lines.append("Provide a valid CoreweaveApiCredential.")
            err_msg_lines.append("DETAIL:")
            err_msg_lines.append(str(mint_error))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwKubeconfigError(err_msg) from mint_error

        config_dict = kubeconfig.as_dict()

        client = KubernetesClient(kubeconfig_dict=config_dict,
                                  namespace=self._spec.namespace)
        self._kubernetes_client = client

        rtnval = self._kubernetes_client
        return rtnval

    def _node_pool_selector(self, *, aspects: Any) -> CwNodePoolSelector:
        """
            Build a :class:`CwNodePoolSelector` from the CoreWeave node-pool
            catalog of the target cluster.

            :param aspects: The lifecycle verb's aspects; an
                :class:`AspectsCoreweave` is forwarded to the node-pool
                lookup, anything else uses the client default.

            :returns: A populated :class:`CwNodePoolSelector`.
        """
        rest_aspects = _coreweave_aspects(aspects)
        node_pools = self._coreweave_client.node_pools.list(
            cluster_id=self._spec.cluster_id, aspects=rest_aspects)
        rtnval = CwNodePoolSelector(node_pools=node_pools)
        return rtnval

    # ------------------------------------------------------------------
    # validate
    # ------------------------------------------------------------------

    def validate(self, *, aspects: Any = None) -> ValidationResult:
        """
            Run shape + semantic validation across the declared workload
            resources.

            :param aspects: Behaviour control. An :class:`AspectsCoreweave`
                is forwarded to the node-pool lookup; ``None`` or any other
                aspects use the CoreWeave client's default.

            :returns: A :class:`ValidationResult`.

            :raises: :class:`CwValidationError` on a hard rejection.
        """
        venue_kind = self._venue.kind
        if venue_kind in _SCHEDULER_KINDS and self._spec.sub_mode != "sunk":
            err_msg_lines = ["The CoreWeave venue ships scheduler enumerants "
                             "but v1 only implements Kubernetes + Sunk."]
            err_msg_lines.append("VENUE KIND: {}".format(venue_kind))
            err_msg_lines.append("To run a Slurm workload set "
                                 "sub_mode='sunk'.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        self._reject_unimplemented_features()

        # A kubeconfig source must be resolvable.
        credential = self._coreweave_client.credential
        if credential is None:
            err_msg_lines = ["No CoreWeave credential is configured."]
            err_msg_lines.append("A CoreweaveApiCredential is required to "
                                 "mint a kubeconfig.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        if self._spec.sub_mode == "sunk":
            # SUNK Self-Service creates its own Node Pools from the
            # SunkCluster's spec.nodes, so the existing pools are not
            # matched and no CSI binding is involved.
            self._validate_sunk()
            rtnval = ValidationResult(ok=True)
            return rtnval

        # Every accelerator-bearing workload must resolve to a node pool.
        selector = self._node_pool_selector(aspects=aspects)
        all_workloads = list(self._spec.jobs) + list(self._spec.services)
        for workload in all_workloads:
            accel = _first_accelerator(workload)
            if accel is not None:
                # match raises CwValidationError when unsatisfiable.
                selector.match(accel_spec=accel)

        # Shared-filesystem mounts require a known CSI binding.
        for workload in all_workloads:
            mounts = getattr(workload, "shared_fs_mounts", None)
            if mounts is None:
                continue
            for mount in mounts:
                fs_name = mount.filesystem_name
                if fs_name not in self._spec.csi_bindings:
                    err_msg_lines = ["A shared-filesystem mount has no CSI "
                                     "StorageClass binding."]
                    err_msg_lines.append("FILESYSTEM: {}".format(fs_name))
                    err_msg_lines.append("Provide an existing_id-backed CSI "
                                         "binding (provision path not in v1).")
                    err_msg = os.linesep.join(err_msg_lines)
                    raise CwValidationError(err_msg)

        rtnval = ValidationResult(ok=True)
        return rtnval

    def _validate_sunk(self) -> None:
        """
            Validate a ``sub_mode='sunk'`` spec that carries
            :class:`SunkSettings`.

            :returns: ``None``.

            :raises: :class:`CwValidationError` naming every problem.
        """
        problems: List[str] = []

        if len(self._spec.services) > 0:
            problems.append("services are not supported with "
                            "sub_mode='sunk' (Slurm runs batch jobs); "
                            "SERVICES: {}".format(", ".join(
                                sorted(svc.name for svc in
                                       self._spec.services))))

        job_names = [job.name for job in self._spec.jobs]
        duplicates = sorted({name for name in job_names
                             if job_names.count(name) > 1})
        if len(duplicates) > 0:
            problems.append("job names must be unique (a re-apply finds the "
                            "run's Slurm jobs by name); DUPLICATES: "
                            "{}".format(", ".join(duplicates)))

        for job in self._spec.jobs:
            command = getattr(job, "command", None) or []
            if len(command) == 0:
                problems.append("job {!r}: a command is required (it runs "
                                "as 'srun --container-image=<image> "
                                "<command>').".format(job.name))
            image = getattr(job, "image", "") or ""
            if "@" in image:
                problems.append("job {!r}: image digests (@) are not "
                                "supported by the Pyxis image reference; "
                                "use a tag.".format(job.name))
            mounts = getattr(job, "shared_fs_mounts", None) or []
            if len(mounts) > 0:
                problems.append("job {!r}: shared_fs_mounts are not "
                                "supported with sub_mode='sunk'; SUNK "
                                "mounts the home directory and its "
                                "storage on every node.".format(job.name))

        if len(problems) > 0:
            err_msg_lines = ["The sub_mode='sunk' spec is not valid."]
            for problem in problems:
                err_msg_lines.append("- {}".format(problem))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        self._spec.sunk.validate(submits_jobs=len(self._spec.jobs) > 0)
        return

    def _reject_unimplemented_features(self) -> None:
        """
            Refuse spec features the CoreWeave venue cannot realise yet.

            - ``sub_mode='sunk'`` without :class:`SunkSettings`: there is no
              SUNK cluster to create and nothing to submit the jobs with.
              The pre-D80 bundle (:meth:`_apply_sunk`) stays dormant.
            - ``vpn_joins``: no Tailscale sidecar or auth key is wired into
              the rendered workloads, so the workloads would never join the
              tailnet (MYT-407).

            :returns: ``None``.

            :raises: :class:`CwValidationError` naming the refused feature.
        """
        if self._spec.sub_mode == "sunk" and self._spec.sunk is None:
            err_msg_lines = ["The CoreWeave venue cannot apply sub_mode='sunk' "
                             "without SunkSettings."]
            err_msg_lines.append("Set CoreweaveWorkloadSpec.sunk: the SUNK "
                                 "Self-Service cluster (cluster_name, node "
                                 "groups) and the slurmrestd settings "
                                 "(restd_url, slurm_user, token source) the "
                                 "Slurm jobs are submitted with.")
            err_msg_lines.append("The pre-D80 in-venue bundle (a MySQL "
                                 "StatefulSet with no root-password setting) "
                                 "is not SUNK and is never applied.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        if len(self._spec.vpn_joins) > 0:
            err_msg_lines = ["The CoreWeave venue cannot join workloads to a "
                             "VPN yet."]
            err_msg_lines.append("VPN JOINS: {}".format(
                ", ".join(sorted(self._spec.vpn_joins.keys()))))
            err_msg_lines.append("Remove vpn_joins from the "
                                 "CoreweaveWorkloadSpec.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        return

    # ------------------------------------------------------------------
    # plan
    # ------------------------------------------------------------------

    def plan(self, *, aspects: Any = None) -> ProvisioningPlan:
        """
            Produce a :class:`ProvisioningPlan` for the declared resources.

            A fresh kubeconfig is ensured, then every Kubernetes resource is
            diffed against the cluster via the interop's ``get`` calls. A
            resource that is absent yields CREATE; a present resource yields
            SKIP. Re-planning an already-applied spec yields only SKIPs.

            :param aspects: Behaviour control.

            :returns: A :class:`ProvisioningPlan`.
        """
        if aspects is None:
            aspects = Aspects()

        kube = self._ensure_kubernetes_client(aspects=aspects)
        namespace = self._spec.namespace

        actions: List[PlannedAction] = []

        # Namespace.
        namespace_present = self._resource_present(
            getter=lambda: kube.namespaces.get(name=namespace))
        if namespace_present is True:
            actions.append(PlannedAction(intent=PlannedActionIntent.SKIP,
                                         resource_kind="Namespace",
                                         resource_name=namespace))
        else:
            actions.append(PlannedAction(intent=PlannedActionIntent.CREATE,
                                         resource_kind="Namespace",
                                         resource_name=namespace))

        if self._spec.sub_mode == "sunk" and self._spec.sunk is not None:
            sunk_actions = self._plan_sunk_cluster(kube=kube,
                                                   namespace=namespace,
                                                   aspects=aspects)
            for entry in sunk_actions:
                actions.append(entry)
        elif self._spec.sub_mode == "sunk":
            sunk_actions = self._plan_sunk(kube=kube, namespace=namespace)
            for entry in sunk_actions:
                actions.append(entry)
        else:
            workload_actions = self._plan_workloads(kube=kube,
                                                    namespace=namespace)
            for entry in workload_actions:
                actions.append(entry)

        rtnval = ProvisioningPlan(actions=actions)
        return rtnval

    def _plan_workloads(self, *, kube: KubernetesClient,
                        namespace: str) -> List[PlannedAction]:
        """
            Plan the Job / Deployment / Service resources.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.

            :returns: A list of :class:`PlannedAction` entries.
        """
        actions: List[PlannedAction] = []

        for job in self._spec.jobs:
            present = self._resource_present(
                getter=lambda name=job.name: kube.jobs.get(
                    name=name, namespace=namespace))
            intent = PlannedActionIntent.SKIP
            if present is False:
                intent = PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=intent, resource_kind="Job",
                                         resource_name=job.name))

        for service in self._spec.services:
            dep_present = self._resource_present(
                getter=lambda name=service.name: kube.deployments.get(
                    name=name, namespace=namespace))
            dep_intent = PlannedActionIntent.SKIP
            if dep_present is False:
                dep_intent = PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=dep_intent,
                                         resource_kind="Deployment",
                                         resource_name=service.name))

            svc_present = self._resource_present(
                getter=lambda name=service.name: kube.services.get(
                    name=name, namespace=namespace))
            svc_intent = PlannedActionIntent.SKIP
            if svc_present is False:
                svc_intent = PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=svc_intent,
                                         resource_kind="Service",
                                         resource_name=service.name))

        return actions

    def _plan_sunk(self, *, kube: KubernetesClient,
                   namespace: str) -> List[PlannedAction]:
        """
            Plan the Sunk Slurm-on-K8s manifest bundle: CREATE for each
            manifest whose resource is absent, SKIP for one that exists.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.

            :returns: A list of :class:`PlannedAction` entries.
        """
        actions: List[PlannedAction] = []
        workload_names = [job.name for job in self._spec.jobs]
        bundle = self._sunk.render(namespace=namespace,
                                   run_id=self._spec.run_id,
                                   workload_names=workload_names)
        for manifest in bundle:
            kind = manifest["kind"]
            name = manifest["metadata"]["name"]
            primitive = getattr(kube, _SUNK_PRIMITIVES[kind])
            present = self._resource_present(
                getter=lambda primitive=primitive, name=name: primitive.get(
                    name=name, namespace=namespace))
            intent = PlannedActionIntent.SKIP
            if present is False:
                intent = PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=intent, resource_kind=kind,
                                         resource_name=name))
        return actions

    def _resource_present(self, *, getter: Any) -> bool:
        """
            Probe whether a Kubernetes resource exists.

            :param getter: A zero-argument callable issuing a ``get``.

            :returns: ``True`` when the resource exists, ``False`` when the
                getter raises (treated as absent).
        """
        try:
            getter()
        except Exception:
            rtnval = False
            return rtnval

        rtnval = True
        return rtnval

    # ------------------------------------------------------------------
    # apply
    # ------------------------------------------------------------------

    def apply(self, *, aspects: Any = None) -> ProvisioningResult:
        """
            Apply the declared resources to the CKS cluster.

            The apply order is namespace ensure -> shared-FS PVCs ->
            Deployments / Jobs / StatefulSets -> Services. When
            ``sub_mode="sunk"`` the Sunk manifest bundle is applied instead
            of the per-workload resources (see :meth:`_apply_sunk`). A
            workload carrying a :class:`VPNJoinSpec` gets a userspace-mode
            Tailscale sidecar.

            :param aspects: Behaviour control.

            :returns: A :class:`ProvisioningResult`.

            :raises: :class:`CwValidationError` when the spec asks for a
                feature the venue cannot realise yet (Sunk, VPN joins).
        """
        if aspects is None:
            aspects = Aspects()

        # Refuse before touching the cluster rather than report resources
        # that were never created.
        self._reject_unimplemented_features()
        if self._spec.sub_mode == "sunk":
            # The SUNK settings decide where a token is sent (https unless
            # opted out): check them even when validate was not called.
            self._validate_sunk()

        kube = self._ensure_kubernetes_client(aspects=aspects)
        namespace = self._spec.namespace
        run_id = self._spec.run_id

        created: List[ProvisionedResource] = []

        # Namespace ensure (idempotent at the interop level).
        namespace_labels = {RUN_ID_LABEL: run_id}
        ns_info = kube.namespaces.apply(
            spec=NamespaceSpec(name=namespace, labels=namespace_labels))
        created.append(ProvisionedResource(kind="Namespace",
                                           name=ns_info.name,
                                           venue_id=ns_info.name,
                                           attributes={}))

        if self._spec.sub_mode == "sunk":
            # _reject_unimplemented_features guarantees SunkSettings here.
            sunk_resources = self._apply_sunk_cluster(
                kube=kube, namespace=namespace, run_id=run_id,
                aspects=aspects)
            for entry in sunk_resources:
                created.append(entry)
        else:
            workload_resources = self._apply_workloads(kube=kube,
                                                       namespace=namespace,
                                                       run_id=run_id,
                                                       aspects=aspects)
            for entry in workload_resources:
                created.append(entry)

        self._record_vpn_devices()

        rtnval = ProvisioningResult(created=created)
        return rtnval

    def _record_vpn_devices(self) -> None:
        """
            Record the Tailscale device identifier of every VPN-joined
            workload so :meth:`destroy` can de-register them.

            A CoreWeave workload pod joins the tailnet under a hostname
            equal to the workload name, which is the identifier the VPN
            control plane de-registers.

            :returns: ``None``.
        """
        if self._vpn_control_plane is None:
            return

        for workload_name in self._spec.vpn_joins.keys():
            if workload_name not in self._registered_vpn_devices:
                self._registered_vpn_devices.append(workload_name)

        return

    @property
    def registered_vpn_devices(self) -> List[str]:
        """
            The Tailscale device identifiers recorded by the last apply.

            :returns: A defensive copy of the recorded device id list.
        """
        rtnval = list(self._registered_vpn_devices)
        return rtnval

    def _apply_workloads(self, *, kube: KubernetesClient, namespace: str,
                         run_id: str,
                         aspects: Any) -> List[ProvisionedResource]:
        """
            Apply the Job / Deployment / Service resources.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The apply aspects, forwarded to the node-pool
                lookup.

            :returns: A list of :class:`ProvisionedResource` entries.
        """
        selector = self._node_pool_selector(aspects=aspects)
        renderer = CwManifestRenderer(selector=selector,
                                      label_translator=self._labels)

        created: List[ProvisionedResource] = []

        for job in self._spec.jobs:
            job_spec = renderer.render_job(workload=job, run_id=run_id)
            job_info = kube.jobs.apply(spec=job_spec, namespace=namespace)
            created.append(ProvisionedResource(kind="Job", name=job_info.name,
                                               venue_id=job_info.name,
                                               attributes={"phase":
                                                           job_info.phase}))

        for service in self._spec.services:
            dep_spec = renderer.render_service_deployment(workload=service,
                                                          run_id=run_id)
            dep_info = kube.deployments.apply(spec=dep_spec,
                                              namespace=namespace)
            created.append(ProvisionedResource(kind="Deployment",
                                               name=dep_info.name,
                                               venue_id=dep_info.name,
                                               attributes={}))

            svc_spec = renderer.render_service_service(workload=service,
                                                       run_id=run_id)
            svc_info = kube.services.apply(spec=svc_spec, namespace=namespace)
            created.append(ProvisionedResource(kind="Service",
                                               name=svc_info.name,
                                               venue_id=svc_info.name,
                                               attributes={}))

        return created

    def _apply_sunk(self, *, kube: KubernetesClient, namespace: str,
                    run_id: str, aspects: Any) -> List[ProvisionedResource]:
        """
            Apply the LEGACY pre-D80 Sunk manifest bundle.

            Dormant and kept only because released tests pin it (D25):
            :meth:`apply` uses :meth:`_apply_sunk_cluster`. The bundle is
            not SUNK (see :class:`CwSunkRenderer`).

            Each rendered manifest is translated to its typed spec (see
            :func:`_sunk_typed_spec`) and applied, in render order, through
            the StatefulSet, Deployment or DaemonSet primitive. The rendered
            labels carry this run's run-id label, so :meth:`destroy` and
            :meth:`inventory` find the objects. The CoreWeave venue never
            calls the Kubernetes API directly.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The apply aspects. An :class:`AspectsKubernetes`
                is forwarded to every primitive call and makes apply wait
                (``wait_for_ready``) for the StatefulSet and the DaemonSet;
                otherwise the interop defaults apply and nothing is waited
                for.

            :returns: A list of :class:`ProvisionedResource` entries, one per
                applied object.

            :raises: ``KubernetesConflictError`` when a same-named object not
                managed by codecraftai exists; ``KubernetesWaitTimeoutError``
                when a waited-for object is not ready in time.
        """
        kube_aspects = _kubernetes_aspects(aspects)
        wait_for_ready = isinstance(aspects, AspectsKubernetes)

        workload_names = [job.name for job in self._spec.jobs]
        bundle = self._sunk.render(namespace=namespace, run_id=run_id,
                                   workload_names=workload_names)

        created: List[ProvisionedResource] = []
        for manifest in bundle:
            kind = manifest["kind"]
            typed_spec = _sunk_typed_spec(manifest=manifest)
            primitive = getattr(kube, _SUNK_PRIMITIVES[kind])
            info = primitive.apply(spec=typed_spec, namespace=namespace,
                                   aspects=kube_aspects)
            if wait_for_ready is True and kind in _SUNK_WAITABLE_KINDS:
                primitive.wait_for_ready(name=info.name, namespace=namespace,
                                         aspects=kube_aspects)
            created.append(ProvisionedResource(
                kind=kind, name=info.name, venue_id=info.name,
                attributes={"sub_mode": "sunk"}))

        return created

    # ------------------------------------------------------------------
    # destroy
    # ------------------------------------------------------------------

    def destroy(self, *, aspects: Any = None) -> None:
        """
            Destroy previously-applied resources in reverse dependency
            order: Service -> Deployment / Job -> PVC -> Namespace.

            :param aspects: Behaviour control. ``aspects.confirm`` must be
                ``True`` (when the attribute is present).

            :returns: ``None``.

            :raises: :class:`ConfirmationRequiredError` when confirmation is
                withheld.
        """
        if aspects is None:
            aspects = Aspects()

        confirm = getattr(aspects, "confirm", False)
        if confirm is False:
            err_msg_lines = ["The CoreWeave destroy requires confirmation."]
            err_msg_lines.append("Set aspects.confirm=True to proceed.")
            err_msg = os.linesep.join(err_msg_lines)
            raise ConfirmationRequiredError(err_msg)

        kube = self._ensure_kubernetes_client(aspects=aspects)
        namespace = self._spec.namespace

        # The SUNK steps are swept (every step attempted, failures raised at
        # the end) so a SunkCluster that is slow to go away still lets the
        # Secret and job record be removed.
        sweep = DestroySweep(venue_name=self._venue.name)
        sunk_gone = True

        # Reverse-order delete. The interop primitives treat an absent
        # resource as success (idempotent delete).
        if self._spec.sub_mode == "sunk":
            if self._spec.sunk is not None:
                sunk_gone = self._destroy_sunk_cluster(
                    kube=kube, namespace=namespace, run_id=self._spec.run_id,
                    aspects=aspects, sweep=sweep)
            # The legacy names are still checked: an object of that name is
            # deleted only when it carries this run's label.
            self._destroy_sunk(kube=kube, namespace=namespace,
                               run_id=self._spec.run_id)
        else:
            # Only resources carrying this run's run-id label are deleted:
            # a same-named workload of another run or of the operator is
            # left alone.
            run_id = self._spec.run_id
            for service in self._spec.services:
                for primitive in (kube.services, kube.deployments):
                    self._delete_if_owned(primitive=primitive,
                                          name=service.name,
                                          namespace=namespace, run_id=run_id)

            for job in self._spec.jobs:
                self._delete_if_owned(primitive=kube.jobs, name=job.name,
                                      namespace=namespace, run_id=run_id)

        # Shared-filesystem PVCs are torn down after the workloads that
        # mount them.
        self._destroy_pvcs(kube=kube, namespace=namespace)

        # De-register VPN devices durably: a VPN-joined workload joins the
        # tailnet under a hostname equal to its workload name, recomputable
        # from the spec here, and the real device ids are resolved from the
        # control plane — rather than from an apply-process list that is empty
        # on a fresh destroy.
        vpn_hostnames = list(self._spec.vpn_joins.keys())
        deregister_devices_by_hostname(
            vpn_control_plane=self._vpn_control_plane,
            hostnames=vpn_hostnames, aspects=aspects)

        # The namespace is removed only when it is owned by this run.
        # An absent namespace is already destroyed. While the SunkCluster is
        # still being torn down its namespace stays (the operators finalize
        # objects in it); the sweep failure below reports why.
        ns_info = _get_or_none(
            getter=lambda: kube.namespaces.get(name=namespace))

        if ns_info is not None and sunk_gone is True:
            ns_labels = getattr(ns_info, "labels", None)
            if ns_labels is not None:
                owned = ns_labels.get(RUN_ID_LABEL, None) == self._spec.run_id
                if owned is True:
                    kube.namespaces.delete(name=namespace)
        elif ns_info is not None:
            logger.warning("Namespace %s kept: its SunkCluster is not gone "
                           "yet.", namespace)

        sweep.raise_if_failed()
        return

    def _delete_if_owned(self, *, primitive: Any, name: str, namespace: str,
                         run_id: str) -> None:
        """
            Delete a namespaced workload resource when it exists and carries
            this run's run-id label.

            :param primitive: The interop workload primitive.
            :param name: The resource name.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.

            :returns: ``None``.
        """
        info = _get_or_none(
            getter=lambda: primitive.get(name=name, namespace=namespace))
        if info is None:
            return

        if _owned_by_run(info=info, run_id=run_id) is True:
            primitive.delete(name=name, namespace=namespace)

        return

    def _destroy_sunk(self, *, kube: KubernetesClient, namespace: str,
                      run_id: str) -> None:
        """
            Tear down the Sunk Slurm-on-K8s manifest bundle in reverse
            render order.

            The bundle is re-rendered deterministically so every manifest
            it produced at apply-time is matched through the owning
            Kubernetes primitive. The Sunk names are fixed
            (``sunk-mysql``, ``sunk-slurmctld``, ``sunk-slurmd``), so each
            object is deleted only when it carries this run's run-id label
            (MYT-077): a same-named object of another run or of the
            operator is left alone.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.

            :returns: ``None``.
        """
        workload_names = [job.name for job in self._spec.jobs]
        bundle = self._sunk.render(namespace=namespace, run_id=run_id,
                                   workload_names=workload_names)

        for manifest in reversed(bundle):
            kind = manifest["kind"]
            name = manifest["metadata"]["name"]
            primitive = getattr(kube, _SUNK_PRIMITIVES[kind])
            self._delete_if_owned(primitive=primitive, name=name,
                                  namespace=namespace, run_id=run_id)

        return

    def _destroy_pvcs(self, *, kube: KubernetesClient,
                      namespace: str) -> None:
        """
            Delete only the shared-filesystem PVCs this run created.

            CoreWeave v1 shared filesystems are attach-only: every mount binds
            to an ``existing_id``-backed CSI claim that the operator owns and
            that ``apply`` never creates (apply validate() requires the
            existing_id-backed binding and refuses the provision path).  The
            prior destroy deleted a PVC named after every mounted filesystem,
            so it removed user-owned claims this run never provisioned —
            potentially releasing the operator's storage.  Those attach-only
            claims are now left intact.

            When a provision path is added (v1.5), run-created PVCs must carry
            the run's ownership label and be deleted by that label here.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.

            :returns: ``None``.
        """
        pvcs = getattr(kube, "pvcs", None)
        if pvcs is None:
            return

        # No provision path in v1: the run creates no shared-FS PVCs, so there
        # is nothing this run owns to delete.  Deleting the attach-only claims
        # would destroy user-owned storage bindings.
        return

    # ------------------------------------------------------------------
    # inventory
    # ------------------------------------------------------------------

    def inventory(self, *, aspects: Any = None) -> List[ProvisionedResource]:
        """
            Enumerate the Kubernetes resources carrying this run's
            ``codecraftai-run-id`` label.

            :param aspects: Behaviour control.

            :returns: A list of :class:`ProvisionedResource` records.
        """
        if aspects is None:
            aspects = Aspects()

        kube = self._ensure_kubernetes_client(aspects=aspects)
        namespace = self._spec.namespace
        label_selector = "{}={}".format(RUN_ID_LABEL, self._spec.run_id)

        rtnval: List[ProvisionedResource] = []

        jobs = kube.jobs.list(namespace=namespace,
                              label_selector=label_selector)
        for job_info in jobs:
            rtnval.append(ProvisionedResource(
                kind="Job", name=job_info.name, venue_id=job_info.name,
                attributes={"phase": job_info.phase}))

        deployments = kube.deployments.list(namespace=namespace,
                                            label_selector=label_selector)
        for dep_info in deployments:
            rtnval.append(ProvisionedResource(
                kind="Deployment", name=dep_info.name,
                venue_id=dep_info.name, attributes={}))

        # The Sunk bundle's MySQL StatefulSet and slurmd DaemonSet.
        statefulsets = kube.statefulsets.list(namespace=namespace,
                                              label_selector=label_selector)
        for sts_info in statefulsets:
            rtnval.append(ProvisionedResource(
                kind="StatefulSet", name=sts_info.name,
                venue_id=sts_info.name, attributes={}))

        daemonsets = kube.daemonsets.list(namespace=namespace,
                                          label_selector=label_selector)
        for ds_info in daemonsets:
            rtnval.append(ProvisionedResource(
                kind="DaemonSet", name=ds_info.name,
                venue_id=ds_info.name, attributes={}))

        if self._spec.sub_mode == "sunk" and self._spec.sunk is not None:
            sunk_entries = self._inventory_sunk_cluster(
                kube=kube, namespace=namespace,
                label_selector=label_selector, aspects=aspects)
            for entry in sunk_entries:
                rtnval.append(entry)

        services = kube.services.list(namespace=namespace,
                                      label_selector=label_selector)
        for svc_info in services:
            attributes = {}
            cluster_ip = getattr(svc_info, "cluster_ip", None)
            if cluster_ip is not None:
                attributes["cluster_ip"] = cluster_ip
            rtnval.append(ProvisionedResource(
                kind="Service", name=svc_info.name,
                venue_id=svc_info.name, attributes=attributes))

        self._persist_inventory(resources=rtnval)

        return rtnval

    # ------------------------------------------------------------------
    # SUNK Self-Service (sub_mode="sunk" with SunkSettings, D80)
    # ------------------------------------------------------------------

    def _sunk_api(self, *, kube: Any) -> CwSunkKubeApi:
        """
            Build the SunkCluster / Secret API over the client's REST
            client.

            :param kube: The :class:`KubernetesClient`.

            :returns: A :class:`CwSunkKubeApi`.

            :raises: :class:`CwKubeconfigError` when the client exposes no
                REST client.
        """
        api_client = getattr(kube, "api_client", None)
        if api_client is None or not hasattr(api_client, "request"):
            err_msg_lines = ["The Kubernetes client exposes no REST client "
                             "(api_client.request)."]
            err_msg_lines.append("The SUNK sub-mode needs interop-kubernetes' "
                                 "KubernetesClient to create the SunkCluster "
                                 "and its Secret.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwKubeconfigError(err_msg)
        rtnval = CwSunkKubeApi(api_client=api_client)
        return rtnval

    def _plan_sunk_cluster(self, *, kube: KubernetesClient, namespace: str,
                           aspects: Any) -> List[PlannedAction]:
        """
            Plan the SUNK Self-Service resources: the SCIM Secret (when a
            token is set), the SunkCluster, the run's job record ConfigMap
            and one SlurmJob per job.

            Objects of the run's names that are not labelled for it are a
            :class:`CwConflictError`, exactly as apply would raise. A
            SlurmJob is SKIP when the run's job record holds it, or when the
            run's SunkCluster is Ready and slurmrestd lists it; otherwise it
            is CREATE (pending). slurmrestd and the cluster's JWT signing
            key are touched only for the run's own Ready SunkCluster.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param aspects: The plan aspects.

            :returns: A list of :class:`PlannedAction` entries.

            :raises: :class:`CwConflictError`.
        """
        self._validate_sunk()

        settings = self._spec.sunk
        run_id = self._spec.run_id
        sunk_aspects = _sunk_aspects(aspects)
        api = self._sunk_api(kube=kube)
        actions: List[PlannedAction] = []

        if settings.scim_token is not None:
            secret_name = scim_secret_name(cluster_name=settings.cluster_name)
            secret = api.get_secret_metadata(name=secret_name,
                                             namespace=namespace,
                                             aspects=sunk_aspects)
            if secret is not None:
                self._check_secret_owner(metadata=secret, namespace=namespace,
                                         run_id=run_id)
            intent = PlannedActionIntent.SKIP if secret is not None \
                else PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=intent,
                                         resource_kind="Secret",
                                         resource_name=secret_name))

        cluster = api.get_sunk_cluster(name=settings.cluster_name,
                                       namespace=namespace,
                                       aspects=sunk_aspects)
        if cluster is not None and _is_deleting(cluster) is True:
            # apply waits for it to go away and creates a new one.
            cluster = None
        if cluster is not None:
            self._check_cluster_owner(obj=cluster, namespace=namespace,
                                      run_id=run_id)
        else:
            self._check_no_other_active(api=api, namespace=namespace,
                                        aspects=sunk_aspects)
        intent = PlannedActionIntent.SKIP if cluster is not None \
            else PlannedActionIntent.CREATE
        actions.append(PlannedAction(intent=intent,
                                     resource_kind="SunkCluster",
                                     resource_name=settings.cluster_name))

        if len(self._spec.jobs) == 0:
            return actions

        record_name = self._job_record_name()
        recorded, record_obj = self._read_job_record(api=api,
                                                     namespace=namespace,
                                                     aspects=sunk_aspects)
        intent = PlannedActionIntent.SKIP if record_obj is not None \
            else PlannedActionIntent.CREATE
        actions.append(PlannedAction(intent=intent, resource_kind="ConfigMap",
                                     resource_name=record_name))

        listed: Dict[str, Dict[str, Any]] = {}
        unrecorded = [job for job in self._spec.jobs
                      if job.name not in recorded]
        if len(unrecorded) > 0 and cluster is not None \
                and _is_ready(cluster) is True:
            client = self._slurm_client(api=api, namespace=namespace,
                                        aspects=sunk_aspects)
            try:
                listed = self._existing_run_jobs(
                    jobs=client.list_jobs(aspects=sunk_aspects))
            finally:
                client.close()

        for job in self._spec.jobs:
            known = job.name in recorded or job.name in listed
            intent = PlannedActionIntent.SKIP if known \
                else PlannedActionIntent.CREATE
            actions.append(PlannedAction(intent=intent,
                                         resource_kind="SlurmJob",
                                         resource_name=job.name))

        return actions

    def _apply_sunk_cluster(self, *, kube: KubernetesClient, namespace: str,
                            run_id: str,
                            aspects: Any) -> List[ProvisionedResource]:
        """
            Apply SUNK Self-Service and submit the spec's jobs.

            1. The SCIM token Secret ``<cluster>-nsscache-scim-secret``
               (only when a token is set), labelled for the run.
            2. The ``SunkCluster`` custom resource, labelled for the run,
               after checking that no other SunkCluster is active in the
               cluster ("Only one SunkCluster can be active in a cluster at
               a time", Create a SUNK Self-Service cluster). A SunkCluster
               of the run that is being deleted is waited out first.
            3. Wait until its ``Ready`` condition is ``True``.
            4. Submit each job through slurmrestd once. The submitted job
               ids are recorded in the run-labelled ConfigMap
               ``<cluster>-ccai-slurm-jobs``; a job the record holds is
               never submitted again, whatever slurmctld still lists
               (slurmctld forgets finished jobs after ``MinJobAge``).

            Existing objects that carry this run's label are reused as they
            are (not updated); same-named objects without it are a
            :class:`CwConflictError`, never adopted or overwritten.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The apply aspects. An :class:`AspectsKubernetes`
                sets the request timeout, the readiness wait
                (``completion_timeout`` / ``completion_interval``) and read
                retries (``max_attempts``); otherwise
                :data:`DEFAULT_SUNK_ASPECTS` applies.

            :returns: The Secret, SunkCluster and SlurmJob resources (plus
                the job record ConfigMap when jobs are declared).

            :raises: :class:`CwConflictError`, :class:`CwSunkClusterError`,
                :class:`CwSunkTimeoutError`, :class:`CwSlurmSubmitError`.
        """
        settings = self._spec.sunk
        sunk_aspects = _sunk_aspects(aspects)
        api = self._sunk_api(kube=kube)

        created: List[ProvisionedResource] = []

        if settings.scim_token is not None:
            created.append(self._ensure_scim_secret(
                api=api, namespace=namespace, run_id=run_id,
                aspects=sunk_aspects))

        created.append(self._ensure_sunk_cluster(api=api, namespace=namespace,
                                                 run_id=run_id,
                                                 aspects=sunk_aspects))

        if len(self._spec.jobs) > 0:
            # Check the record's ownership before waiting, so a conflict is
            # reported at once rather than after the readiness wait.
            self._read_job_record(api=api, namespace=namespace,
                                  aspects=sunk_aspects)

        self._wait_for_sunk_ready(api=api, namespace=namespace,
                                  aspects=sunk_aspects)

        if len(self._spec.jobs) > 0:
            job_resources = self._submit_slurm_jobs(api=api,
                                                    namespace=namespace,
                                                    run_id=run_id,
                                                    aspects=sunk_aspects)
            for entry in job_resources:
                created.append(entry)

        return created

    # ------------------------------------------------- ownership checks

    def _check_secret_owner(self, *, metadata: Dict[str, Any],
                            namespace: str, run_id: str) -> None:
        """
            Refuse a SCIM Secret not labelled for the run.

            :param metadata: The Secret's metadata.
            :param namespace: The namespace.
            :param run_id: The ccai run identifier.

            :raises: :class:`CwConflictError`.
        """
        if _labels_of(metadata).get(RUN_ID_LABEL, None) == run_id:
            return
        name = scim_secret_name(cluster_name=self._spec.sunk.cluster_name)
        err_msg_lines = ["A Secret with the SCIM token Secret's name "
                         "exists and is not labelled for this run; it "
                         "is not overwritten."]
        err_msg_lines.append("SECRET: {}/{}".format(namespace, name))
        err_msg_lines.append("RUN: {}".format(run_id))
        err_msg_lines.append("Remove scim_token from the SunkSettings to "
                             "keep the existing Secret, or delete it.")
        err_msg = os.linesep.join(err_msg_lines)
        raise CwConflictError(err_msg)

    def _check_cluster_owner(self, *, obj: Optional[Dict[str, Any]],
                             namespace: str, run_id: str) -> None:
        """
            Refuse a SunkCluster of the run's name not labelled for it.

            :param obj: The SunkCluster (``None`` counts as foreign: it
                vanished during a create race).
            :param namespace: The namespace.
            :param run_id: The ccai run identifier.

            :raises: :class:`CwConflictError`.
        """
        if _labels_of(obj).get(RUN_ID_LABEL, None) == run_id:
            return
        err_msg_lines = ["A SunkCluster of that name exists and is not "
                         "labelled for this run; it is not adopted."]
        err_msg_lines.append("SUNKCLUSTER: {}/{}".format(
            namespace, self._spec.sunk.cluster_name))
        err_msg_lines.append("RUN: {}".format(run_id))
        err_msg = os.linesep.join(err_msg_lines)
        raise CwConflictError(err_msg)

    def _check_no_other_active(self, *, api: CwSunkKubeApi, namespace: str,
                               aspects: AspectsKubernetes) -> None:
        """
            Refuse when another SunkCluster is active in the CKS cluster.
            SunkClusters being deleted (``deletionTimestamp`` set) do not
            count.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The run's namespace.
            :param aspects: The SUNK aspects.

            :raises: :class:`CwSunkClusterError` when the SunkCluster API is
                not served (404); :class:`CwConflictError`.
        """
        name = self._spec.sunk.cluster_name
        listed: Optional[List[Dict[str, Any]]] = None
        try:
            listed = api.list_sunk_clusters(aspects=aspects)
        except Exception as list_error:
            if _api_status(list_error) != 404:
                raise
        if listed is None:
            # Raised outside the except block (no chained context).
            err_msg_lines = ["The SunkCluster API is not served by the "
                             "CKS cluster (404)."]
            err_msg_lines.append("CLUSTER: {}".format(self._spec.cluster_id))
            err_msg_lines.append("CoreWeave installs the "
                                 "sunkclusters.sunk.coreweave.com CRD on "
                                 "CKS clusters; if it is missing, contact "
                                 "CoreWeave Support.")
            err_msg = os.linesep.join(err_msg_lines)
            raise CwSunkClusterError(err_msg)

        others = []
        for item in listed:
            meta = item.get("metadata", None) or {}
            if _is_deleting(item) is True:
                continue
            if (meta.get("name", None), meta.get("namespace", None)) \
                    != (name, namespace):
                others.append("{}/{}".format(meta.get("namespace", ""),
                                             meta.get("name", "")))
        if len(others) > 0:
            err_msg_lines = ["Another SunkCluster is active in the CKS "
                             "cluster; SUNK Self-Service allows one at "
                             "a time."]
            err_msg_lines.append("CLUSTER: {}".format(self._spec.cluster_id))
            err_msg_lines.append("EXISTING: {}".format(
                ", ".join(sorted(others))))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwConflictError(err_msg)
        return

    # ------------------------------------------------- Secret / cluster

    def _ensure_scim_secret(self, *, api: CwSunkKubeApi, namespace: str,
                            run_id: str,
                            aspects: AspectsKubernetes) -> ProvisionedResource:
        """
            Create the SCIM token Secret unless the run already has it.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The SUNK aspects.

            :returns: The Secret's :class:`ProvisionedResource` (no data).

            :raises: :class:`CwConflictError` when a same-named Secret not
                labelled for this run exists.
        """
        settings = self._spec.sunk
        name = scim_secret_name(cluster_name=settings.cluster_name)

        metadata = api.get_secret_metadata(name=name, namespace=namespace,
                                           aspects=aspects)
        if metadata is None:
            manifest = self._sunk.render_scim_secret(settings=settings,
                                                     namespace=namespace,
                                                     run_id=run_id)
            raced = False
            try:
                api.create_secret(manifest=manifest, namespace=namespace,
                                  aspects=aspects)
                logger.info("Created Secret %s/%s for run %s.", namespace,
                            name, run_id)
            except Exception as create_error:
                if _api_status(create_error) != 409:
                    raise
                raced = True
            # The manifest holds the token: drop it now.
            manifest = None
            if raced is True:
                metadata = api.get_secret_metadata(name=name,
                                                   namespace=namespace,
                                                   aspects=aspects)
            else:
                metadata = {"labels": {RUN_ID_LABEL: run_id}}

        self._check_secret_owner(metadata=metadata or {}, namespace=namespace,
                                 run_id=run_id)

        rtnval = ProvisionedResource(kind="Secret", name=name,
                                     venue_id="{}/{}".format(namespace, name),
                                     attributes={"sub_mode": "sunk"})
        return rtnval

    def _ensure_sunk_cluster(self, *, api: CwSunkKubeApi, namespace: str,
                             run_id: str,
                             aspects: AspectsKubernetes) -> ProvisionedResource:
        """
            Create the SunkCluster unless the run already has it.

            A SunkCluster of the run's name that is being deleted is waited
            out (``completion_timeout``) before a new one is created.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The SUNK aspects.

            :returns: The SunkCluster's :class:`ProvisionedResource`.

            :raises: :class:`CwConflictError` when a same-named SunkCluster
                not labelled for this run exists, or another SunkCluster is
                active in the cluster; :class:`CwSunkTimeoutError` when a
                deleting one does not go away in time.
        """
        settings = self._spec.sunk
        name = settings.cluster_name

        existing = api.get_sunk_cluster(name=name, namespace=namespace,
                                        aspects=aspects)
        if existing is not None and _is_deleting(existing) is True:
            self._check_cluster_owner(obj=existing, namespace=namespace,
                                      run_id=run_id)
            self._wait_for_sunk_gone(api=api, namespace=namespace,
                                     aspects=aspects)
            existing = None

        if existing is None:
            self._check_no_other_active(api=api, namespace=namespace,
                                        aspects=aspects)

            manifest = self._sunk.render_sunk_cluster(settings=settings,
                                                      namespace=namespace,
                                                      run_id=run_id)
            raced = False
            try:
                api.create_sunk_cluster(manifest=manifest,
                                        namespace=namespace, aspects=aspects)
                logger.info("Created SunkCluster %s/%s for run %s.",
                            namespace, name, run_id)
            except Exception as create_error:
                if _api_status(create_error) != 409:
                    raise
                raced = True
            if raced is True:
                # Created by someone else between the read and the create:
                # its labels decide below.
                existing = api.get_sunk_cluster(name=name,
                                                namespace=namespace,
                                                aspects=aspects)
            else:
                existing = manifest

        self._check_cluster_owner(obj=existing, namespace=namespace,
                                  run_id=run_id)

        rtnval = ProvisionedResource(kind="SunkCluster", name=name,
                                     venue_id="{}/{}".format(namespace, name),
                                     attributes={"sub_mode": "sunk"})
        return rtnval

    def _wait_for_sunk_ready(self, *, api: CwSunkKubeApi, namespace: str,
                             aspects: AspectsKubernetes) -> Dict[str, Any]:
        """
            Poll the SunkCluster until its aggregate ``Ready`` condition is
            ``True`` (SunkCluster reference, "Status conditions").

            Only the documented failure fails at once: ``ValidationSucceeded``
            with ``reason: Error`` ("When it doesn't, the reason is Error and
            the message gives the cause"); the operator does not reconcile
            such a cluster. Every other state, ``ValidationSucceeded`` False
            while reconciling and other conditions in ``Error`` (quota,
            storage) included, is waited on and reported in the timeout
            error.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The target namespace.
            :param aspects: ``completion_timeout`` bounds the wait and
                ``completion_interval`` spaces the polls.

            :returns: The ready SunkCluster object.

            :raises: :class:`CwSunkClusterError`, :class:`CwSunkTimeoutError`.
        """
        name = self._spec.sunk.cluster_name
        timeout = float(aspects.completion_timeout)
        interval = max(0.0, float(aspects.completion_interval))
        deadline = time.monotonic() + timeout
        logger.info("Waiting up to %ss for SunkCluster %s/%s to be Ready.",
                    timeout, namespace, name)

        pending: List[str] = []
        while True:
            obj = api.get_sunk_cluster(name=name, namespace=namespace,
                                       aspects=aspects)
            if obj is None or _is_deleting(obj) is True:
                err_msg_lines = ["The SunkCluster disappeared or is being "
                                 "deleted while provisioning waited for it."]
                err_msg_lines.append("SUNKCLUSTER: {}/{}".format(namespace,
                                                                  name))
                err_msg = os.linesep.join(err_msg_lines)
                raise CwSunkClusterError(err_msg)

            if _is_ready(obj) is True:
                logger.info("SunkCluster %s/%s is Ready.", namespace, name)
                rtnval = obj
                return rtnval

            conditions = _conditions_of(obj)
            validation = conditions.get("ValidationSucceeded", None)
            if validation is not None \
                    and validation.get("reason", None) == "Error":
                err_msg_lines = ["The SUNK operator refused the "
                                 "SunkCluster."]
                err_msg_lines.append("SUNKCLUSTER: {}/{}".format(namespace,
                                                                  name))
                err_msg_lines.append("ValidationSucceeded: {}".format(
                    validation.get("message", "")))
                err_msg = os.linesep.join(err_msg_lines)
                raise CwSunkClusterError(err_msg)

            pending = []
            for cond_type in sorted(conditions.keys()):
                condition = conditions[cond_type]
                if str(condition.get("status", "")) != "True":
                    pending.append("{} ({}): {}".format(
                        cond_type, condition.get("reason", ""),
                        condition.get("message", "")))

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))

        err_msg_lines = ["The SunkCluster did not become Ready in time."]
        err_msg_lines.append("SUNKCLUSTER: {}/{}".format(namespace, name))
        err_msg_lines.append("TIMEOUT: {}s (aspects.completion_timeout)".format(
            timeout))
        for line in pending:
            err_msg_lines.append("- {}".format(line))
        err_msg = os.linesep.join(err_msg_lines)
        raise CwSunkTimeoutError(err_msg)

    def _wait_for_sunk_gone(self, *, api: CwSunkKubeApi, namespace: str,
                            aspects: AspectsKubernetes) -> None:
        """
            Poll until the SunkCluster is gone (404).

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The target namespace.
            :param aspects: ``completion_timeout`` bounds the wait and
                ``completion_interval`` spaces the polls.

            :returns: ``None``.

            :raises: :class:`CwSunkTimeoutError` when it is still there.
        """
        name = self._spec.sunk.cluster_name
        timeout = float(aspects.completion_timeout)
        interval = max(0.0, float(aspects.completion_interval))
        deadline = time.monotonic() + timeout

        while True:
            obj = api.get_sunk_cluster(name=name, namespace=namespace,
                                       aspects=aspects)
            if obj is None:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))

        err_msg_lines = ["The SunkCluster was not gone in time after its "
                         "deletion."]
        err_msg_lines.append("SUNKCLUSTER: {}/{}".format(namespace, name))
        err_msg_lines.append("TIMEOUT: {}s (aspects.completion_timeout)".format(
            timeout))
        err_msg = os.linesep.join(err_msg_lines)
        raise CwSunkTimeoutError(err_msg)

    # ------------------------------------------------------- Slurm jobs

    def _slurm_client(self, *, api: CwSunkKubeApi, namespace: str,
                      aspects: AspectsKubernetes) -> SlurmRestClient:
        """
            Build the slurmrestd client with the run's token: the caller's
            ``jwt_token``, or an HS256 token minted from the cluster's JWT
            signing key (Secret ``jwt_secret_name``, key ``jwt.key``, in the
            SunkCluster namespace). Callers only use it for the run's own
            SunkCluster.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The SunkCluster namespace.
            :param aspects: The SUNK aspects.

            :returns: A :class:`SlurmRestClient`.

            :raises: :class:`CwSlurmSubmitError` when the signing key cannot
                be read or the token is malformed.
        """
        settings = self._spec.sunk
        token = settings.jwt_token
        if token is None:
            secret_name = settings.effective_jwt_secret_name
            key: Optional[bytes] = None
            missing: Optional[str] = None
            try:
                key = api.read_secret_value(name=secret_name,
                                            namespace=namespace,
                                            key=_JWT_SECRET_KEY,
                                            aspects=aspects)
            except LookupError as lookup_error:
                missing = str(lookup_error)
            if missing is not None:
                err_msg_lines = ["No Slurm token: the JWT signing key could "
                                 "not be read."]
                err_msg_lines.append(missing)
                err_msg_lines.append("Set SunkSettings.jwt_secret_name to the "
                                     "Secret holding jwt.key, or pass "
                                     "jwt_token.")
                err_msg = os.linesep.join(err_msg_lines)
                raise CwSlurmSubmitError(err_msg)
            token = mint_slurm_jwt(signing_key=key, user=settings.slurm_user,
                                   lifespan_seconds=settings.jwt_lifespan_seconds,
                                   now=int(time.time()))
            key = None

        # SlurmRestClient refuses a token that is not a compact JWT.
        rtnval = SlurmRestClient(base_url=settings.restd_url,
                                 api_version=settings.rest_api_version,
                                 user=settings.slurm_user, token=token,
                                 session=self._slurm_rest_session)
        return rtnval

    def _existing_run_jobs(self, *, jobs: List[Dict[str, Any]]
                           ) -> Dict[str, Dict[str, Any]]:
        """
            The listed jobs of this run, by job name (``comment`` is the
            run-id marker).

            :param jobs: The ``jobs[]`` records slurmctld lists.

            :returns: ``job name -> job record``.
        """
        marker = "{}{}".format(SLURM_JOB_COMMENT_PREFIX, self._spec.run_id)
        rtnval: Dict[str, Dict[str, Any]] = {}
        for job in jobs:
            if job_comment(job) == marker and "name" in job:
                rtnval[str(job["name"])] = job
        return rtnval

    def _job_record_name(self) -> str:
        """
            The name of the run's job record ConfigMap.

            :returns: ``<cluster>-ccai-slurm-jobs``.
        """
        rtnval = "{}{}".format(self._spec.sunk.cluster_name,
                               _JOB_RECORD_SUFFIX)
        return rtnval

    def _read_job_record(self, *, api: CwSunkKubeApi, namespace: str,
                         aspects: AspectsKubernetes) -> Any:
        """
            Read the run's job record.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The namespace.
            :param aspects: The SUNK aspects.

            :returns: ``(job name -> job id, ConfigMap or None)``.

            :raises: :class:`CwConflictError` when a ConfigMap of that name
                is not labelled for the run or its record is unreadable.
        """
        name = self._job_record_name()
        obj = api.get_configmap(name=name, namespace=namespace,
                                aspects=aspects)
        if obj is None:
            rtnval = ({}, None)
            return rtnval

        recorded: Optional[Dict[str, int]] = None
        if _labels_of(obj).get(RUN_ID_LABEL, None) == self._spec.run_id:
            text = (obj.get("data", None) or {}).get(_JOB_RECORD_KEY, None)
            try:
                payload = json.loads(text) if text is not None else {}
                jobs = payload.get("jobs", {}) if isinstance(payload, dict) \
                    else None
                if isinstance(jobs, dict) and all(
                        isinstance(v, int) for v in jobs.values()):
                    recorded = {str(k): int(v) for k, v in jobs.items()}
            except (TypeError, ValueError):
                recorded = None

        if recorded is None:
            err_msg_lines = ["The Slurm job record ConfigMap is not this "
                             "run's or cannot be read; no job is submitted "
                             "(it could be submitted twice)."]
            err_msg_lines.append("CONFIGMAP: {}/{}".format(namespace, name))
            err_msg_lines.append("RUN: {}".format(self._spec.run_id))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwConflictError(err_msg)

        rtnval = (recorded, obj)
        return rtnval

    def _write_job_record(self, *, api: CwSunkKubeApi, namespace: str,
                          recorded: Dict[str, int],
                          current: Optional[Dict[str, Any]],
                          aspects: AspectsKubernetes) -> None:
        """
            Create or replace the run's job record.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The namespace.
            :param recorded: ``job name -> job id``.
            :param current: The ConfigMap as last read/written, or ``None``.
            :param aspects: The SUNK aspects.

            :returns: ``None``.
        """
        payload = json.dumps({"run_id": self._spec.run_id,
                              "jobs": dict(sorted(recorded.items()))},
                             sort_keys=True)
        metadata: Dict[str, Any] = {
            "name": self._job_record_name(), "namespace": namespace,
            "labels": {RUN_ID_LABEL: self._spec.run_id}}
        if current is not None:
            version = (current.get("metadata", None) or {}).get(
                "resourceVersion", None)
            if version is not None:
                metadata["resourceVersion"] = version
        manifest = {"apiVersion": "v1", "kind": "ConfigMap",
                    "metadata": metadata, "data": {_JOB_RECORD_KEY: payload}}
        if current is None:
            api.create_configmap(manifest=manifest, namespace=namespace,
                                 aspects=aspects)
        else:
            api.replace_configmap(manifest=manifest, namespace=namespace,
                                  aspects=aspects)
        return

    def _submit_slurm_jobs(self, *, api: CwSunkKubeApi, namespace: str,
                           run_id: str,
                           aspects: AspectsKubernetes
                           ) -> List[ProvisionedResource]:
        """
            Submit the spec's jobs through slurmrestd and report their ids
            and states.

            A job is submitted only when neither the run's job record nor
            slurmctld (run-id comment) knows it; each submission is recorded
            at once, so a failure later in the loop keeps the record.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The SunkCluster namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The SUNK aspects.

            :returns: The job record ConfigMap and one ``SlurmJob`` resource
                per job (``venue_id`` is the Slurm job id; attributes
                ``job_id``, ``job_state`` (empty once slurmctld forgot the
                job), ``submitted``).

            :raises: :class:`CwSlurmSubmitError` (jobs submitted before the
                failure stay submitted and recorded; destroy removes the
                cluster); :class:`CwConflictError` for a foreign record.
        """
        recorded, record_obj = self._read_job_record(api=api,
                                                     namespace=namespace,
                                                     aspects=aspects)
        client = self._slurm_client(api=api, namespace=namespace,
                                    aspects=aspects)
        try:
            rtnval = self._submit_with(api=api, client=client,
                                       namespace=namespace, run_id=run_id,
                                       recorded=recorded,
                                       record_obj=record_obj, aspects=aspects)
        finally:
            client.close()
        return rtnval

    def _submit_with(self, *, api: CwSunkKubeApi, client: SlurmRestClient,
                     namespace: str, run_id: str, recorded: Dict[str, int],
                     record_obj: Optional[Dict[str, Any]],
                     aspects: AspectsKubernetes) -> List[ProvisionedResource]:
        """
            Submit the spec's jobs with a ready client (see
            :meth:`_submit_slurm_jobs`).

            :param api: The :class:`CwSunkKubeApi`.
            :param client: The :class:`SlurmRestClient`.
            :param namespace: The namespace.
            :param run_id: The ccai run identifier.
            :param recorded: ``job name -> job id`` from the record.
            :param record_obj: The record ConfigMap, or ``None``.
            :param aspects: The SUNK aspects.

            :returns: The record ConfigMap and the ``SlurmJob`` resources.
        """
        settings = self._spec.sunk
        listed_jobs = client.list_jobs(aspects=aspects)
        by_id = {}
        for listed in listed_jobs:
            if isinstance(listed.get("job_id", None), int):
                by_id[listed["job_id"]] = listed
        by_name = self._existing_run_jobs(jobs=listed_jobs)

        jobs_out: List[ProvisionedResource] = []
        for job in self._spec.jobs:
            submitted = False
            if job.name in recorded:
                job_id = recorded[job.name]
                record = by_id.get(job_id, None)
            elif job.name in by_name:
                record = by_name[job.name]
                job_id = int(record.get("job_id", 0))
            else:
                body = self._sunk.render_job_submission(job=job,
                                                        settings=settings,
                                                        run_id=run_id)
                job_id = client.submit_job(body=body, aspects=aspects)
                submitted = True
                record = None

            if job.name not in recorded:
                recorded[job.name] = job_id
                record_obj = self._record_or_fail(
                    api=api, namespace=namespace, recorded=recorded,
                    current=record_obj, job_name=job.name, job_id=job_id,
                    aspects=aspects)

            if submitted is True:
                record = client.get_job(job_id=job_id, aspects=aspects)

            states = job_states(record) if record is not None else []
            jobs_out.append(ProvisionedResource(
                kind="SlurmJob", name=job.name, venue_id=str(job_id),
                attributes={"sub_mode": "sunk", "job_id": job_id,
                            "job_state": states, "submitted": submitted,
                            "listed_by_slurmctld": record is not None}))

        record_name = self._job_record_name()
        created: List[ProvisionedResource] = [ProvisionedResource(
            kind="ConfigMap", name=record_name,
            venue_id="{}/{}".format(namespace, record_name),
            attributes={"sub_mode": "sunk"})]
        for entry in jobs_out:
            created.append(entry)
        return created

    def _record_or_fail(self, *, api: CwSunkKubeApi, namespace: str,
                        recorded: Dict[str, int],
                        current: Optional[Dict[str, Any]], job_name: str,
                        job_id: int,
                        aspects: AspectsKubernetes) -> Dict[str, Any]:
        """
            Write the job record after a submission; a failure names the
            submitted job so it is not lost.

            :param api: The :class:`CwSunkKubeApi`.
            :param namespace: The namespace.
            :param recorded: ``job name -> job id`` including the new job.
            :param current: The record ConfigMap, or ``None``.
            :param job_name: The job just recorded.
            :param job_id: Its Slurm job id.
            :param aspects: The SUNK aspects.

            :returns: The record ConfigMap as now stored.

            :raises: :class:`CwSlurmSubmitError` when the write fails.
        """
        failure: Optional[str] = None
        try:
            self._write_job_record(api=api, namespace=namespace,
                                   recorded=recorded, current=current,
                                   aspects=aspects)
        except Exception as write_error:
            failure = "{}: {}".format(type(write_error).__name__, write_error)
        if failure is not None:
            err_msg_lines = ["A Slurm job was submitted but could not be "
                             "recorded; a re-apply within slurmctld's "
                             "MinJobAge still finds it, later it could be "
                             "submitted again."]
            err_msg_lines.append("JOB: {} (Slurm job id {})".format(job_name,
                                                                    job_id))
            err_msg_lines.append("DETAIL: {}".format(failure))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwSlurmSubmitError(err_msg)

        rtnval = api.get_configmap(name=self._job_record_name(),
                                   namespace=namespace, aspects=aspects)
        if rtnval is None:
            rtnval = {"metadata": {}}
        return rtnval

    # ---------------------------------------------------------- destroy

    def _destroy_sunk_cluster(self, *, kube: KubernetesClient,
                              namespace: str, run_id: str, aspects: Any,
                              sweep: DestroySweep) -> bool:
        """
            Delete the SunkCluster, the job record and the SCIM Secret when
            they carry this run's label; anything else of those names is
            left alone (and named in a warning). Absent objects are already
            destroyed. Each step is swept: a failure is recorded and the
            other steps still run.

            After deleting the SunkCluster, destroy polls until it is gone
            (``completion_timeout`` / ``completion_interval``, D31); the
            operators tear down its Node Pools, NodeSets, SlurmCluster and
            the jobs in it meanwhile. A timeout is a sweep failure.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.
            :param aspects: The destroy aspects.
            :param sweep: The destroy's :class:`DestroySweep`.

            :returns: ``True`` unless the run's SunkCluster may still exist
                (then the namespace must stay).
        """
        settings = self._spec.sunk
        sunk_aspects = _sunk_aspects(aspects)
        api = self._sunk_api(kube=kube)

        def _cluster_step() -> None:
            cluster = api.get_sunk_cluster(name=settings.cluster_name,
                                           namespace=namespace,
                                           aspects=sunk_aspects)
            if cluster is None:
                return
            if _labels_of(cluster).get(RUN_ID_LABEL, None) != run_id:
                logger.warning("SunkCluster %s/%s is not labelled for run "
                               "%s; left in place.", namespace,
                               settings.cluster_name, run_id)
                return
            if _is_deleting(cluster) is False:
                api.delete_sunk_cluster(name=settings.cluster_name,
                                        namespace=namespace,
                                        aspects=sunk_aspects)
                logger.info("Deleted SunkCluster %s/%s of run %s; waiting "
                            "for it to be gone.", namespace,
                            settings.cluster_name, run_id)
            self._wait_for_sunk_gone(api=api, namespace=namespace,
                                     aspects=sunk_aspects)
            return

        sunk_gone = sweep.attempt(
            step="sunkcluster {}/{}".format(namespace, settings.cluster_name),
            func=_cluster_step)

        def _record_step() -> None:
            name = self._job_record_name()
            obj = api.get_configmap(name=name, namespace=namespace,
                                    aspects=sunk_aspects)
            if obj is None:
                return
            if _labels_of(obj).get(RUN_ID_LABEL, None) == run_id:
                api.delete_configmap(name=name, namespace=namespace,
                                     aspects=sunk_aspects)
                logger.info("Deleted ConfigMap %s/%s of run %s.", namespace,
                            name, run_id)
            else:
                logger.warning("ConfigMap %s/%s is not labelled for run %s; "
                               "left in place.", namespace, name, run_id)
            return

        sweep.run(step="slurm job record", func=_record_step)

        def _secret_step() -> None:
            # Checked whether or not a token is set now: an earlier apply of
            # the run may have created it.
            secret_name = scim_secret_name(cluster_name=settings.cluster_name)
            metadata = api.get_secret_metadata(name=secret_name,
                                               namespace=namespace,
                                               aspects=sunk_aspects)
            if metadata is None:
                return
            if _labels_of(metadata).get(RUN_ID_LABEL, None) == run_id:
                api.delete_secret(name=secret_name, namespace=namespace,
                                  aspects=sunk_aspects)
                logger.info("Deleted Secret %s/%s of run %s.", namespace,
                            secret_name, run_id)
            else:
                logger.warning("Secret %s/%s is not labelled for run %s; "
                               "left in place.", namespace, secret_name,
                               run_id)
            return

        sweep.run(step="scim secret", func=_secret_step)

        rtnval = sunk_gone
        return rtnval

    def _inventory_sunk_cluster(self, *, kube: KubernetesClient,
                                namespace: str, label_selector: str,
                                aspects: Any) -> List[ProvisionedResource]:
        """
            List the run's SunkCluster (with its Ready state), job record
            ConfigMap and SCIM Secret.

            :param kube: The :class:`KubernetesClient`.
            :param namespace: The target namespace.
            :param label_selector: The run-id label selector.
            :param aspects: The inventory aspects.

            :returns: The resources found.
        """
        settings = self._spec.sunk
        sunk_aspects = _sunk_aspects(aspects)
        api = self._sunk_api(kube=kube)
        rtnval: List[ProvisionedResource] = []

        for item in api.list_sunk_clusters(aspects=sunk_aspects,
                                           namespace=namespace,
                                           label_selector=label_selector):
            meta = item.get("metadata", None) or {}
            item_name = str(meta.get("name", ""))
            ready = _conditions_of(item).get("Ready", {})
            rtnval.append(ProvisionedResource(
                kind="SunkCluster", name=item_name,
                venue_id="{}/{}".format(namespace, item_name),
                attributes={"ready": str(ready.get("status", "")) == "True",
                            "reason": ready.get("reason", None),
                            "deleting": _is_deleting(item)}))

        record_name = self._job_record_name()
        record = api.get_configmap(name=record_name, namespace=namespace,
                                   aspects=sunk_aspects)
        if record is not None and _labels_of(record).get(
                RUN_ID_LABEL, None) == self._spec.run_id:
            rtnval.append(ProvisionedResource(
                kind="ConfigMap", name=record_name,
                venue_id="{}/{}".format(namespace, record_name),
                attributes={}))

        secret_name = scim_secret_name(cluster_name=settings.cluster_name)
        metadata = api.get_secret_metadata(name=secret_name,
                                           namespace=namespace,
                                           aspects=sunk_aspects)
        if metadata is not None and _labels_of(metadata).get(
                RUN_ID_LABEL, None) == self._spec.run_id:
            rtnval.append(ProvisionedResource(
                kind="Secret", name=secret_name,
                venue_id="{}/{}".format(namespace, secret_name),
                attributes={}))

        return rtnval

    def _persist_inventory(self, *,
                           resources: List[ProvisionedResource]) -> None:
        """
            Persist the inventory snapshot under
            ``.output/provisioning/<runid>/coreweave-inventory.json``.

            Persistence is best-effort; an I/O failure is swallowed so the
            inventory verb still returns its data to the caller.

            :param resources: The :class:`ProvisionedResource` records.

            :returns: ``None``.
        """
        try:
            output_dir = os.path.join(".output", "provisioning",
                                      self._spec.run_id)
            os.makedirs(output_dir, exist_ok=True)

            payload = []
            for resource in resources:
                payload.append({
                    "kind": resource.kind,
                    "name": resource.name,
                    "venue_id": resource.venue_id,
                    "attributes": resource.attributes,
                })

            output_path = os.path.join(output_dir,
                                       "coreweave-inventory.json")
            with open(output_path, "w") as output_handle:
                json.dump(payload, output_handle, indent=2, sort_keys=True)
        except OSError:
            # Inventory persistence is best-effort; the verb result is the
            # authoritative return value.
            pass

        return


__all__ = ["CoreweaveWorkloadProvisioner"]
