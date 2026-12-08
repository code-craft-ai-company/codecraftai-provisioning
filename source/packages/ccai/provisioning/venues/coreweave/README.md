# CoreWeave Workload Provisioner

`CoreweaveWorkloadProvisioner` is a **`WorkloadProvisioner`** (PLAN §7.2) for
the CoreWeave Kubernetes Service (CKS) venue. The unit of provisioning is a
Kubernetes workload graph — Jobs, Deployments, StatefulSets, Services, PVCs —
not a virtual machine. CoreWeave is Kubernetes-native, so this is a
`WorkloadProvisioner`, not a `CloudProvisioner`.

## Auth flow — mint kubeconfig, then drive Kubernetes

Per PLAN §7.6 the venue follows the "mint kubeconfig, chain to Kubernetes"
auth flow. Two interop clients are composed:

1. `codecraftai-interop-coreweave` — `CoreweaveClient` authenticates with a
   `CoreweaveApiCredential`, mints a TTL-managed kubeconfig, and enumerates
   CoreWeave node pools / accelerator metadata. It never speaks the
   Kubernetes API.
2. `codecraftai-interop-kubernetes` — `KubernetesClient` is built from the
   kubeconfig dict the CoreWeave client mints. Every actual resource call
   routes through its workload primitives.

The provisioner's `_ensure_kubernetes_client` mints the kubeconfig once per
run and constructs the `KubernetesClient` from `kubeconfig.as_dict()`.

## Lifecycle

`validate / plan / apply / destroy / inventory` operate over `WorkloadJob`,
`WorkloadService`, and `WorkloadCluster`:

| Neutral model | Kubernetes primitive |
| --- | --- |
| `WorkloadJob` | Kubernetes Job |
| `WorkloadService` | Deployment + Service |
| `CloudAcceleratorSpec(GPU)` | `nodeSelector` + `resources.limits["nvidia.com/gpu"]` |
| `CloudInterconnect(INFINIBAND_*)` | IB-fabric affinity label + `nvidia.com/hostdev` |
| `SharedFsMountSpec` (VAST / WEKA) | PVC bound to a CoreWeave CSI StorageClass |
| `VPNJoinSpec` | userspace-mode Tailscale sidecar, or subnet-router DaemonSet |
| neutral tags | Kubernetes labels (sanitised, round-trip identity) |
| `sub_mode="sunk"` + `SunkSettings` | SUNK Self-Service `SunkCluster`; jobs → Slurm batch jobs via slurmrestd |

`validate` rejects `SLURM`/`RAY`/`NOMAD` venue kinds unless
`sub_mode="sunk"`. Idempotency comes from the Kubernetes interop's
read-before-create `apply`; re-planning an applied spec yields only SKIPs.
`inventory` persists a snapshot under
`.output/provisioning/<runid>/coreweave-inventory.json`.

### SUNK sub-mode (D80)

`sub_mode="sunk"` needs `CoreweaveWorkloadSpec(sunk=SunkSettings(...))`;
without it the spec is refused at `validate` and `apply`.

The venue targets **SUNK Self-Service**, the mode CoreWeave recommends for
a new cluster on CKS
([Choose a SUNK operation mode](https://docs.coreweave.com/products/sunk/choose-operation-mode)):
provisioning applies one `SunkCluster` custom resource
(`sunk.coreweave.com/v1alpha1`,
[SunkCluster reference](https://docs.coreweave.com/products/sunk/reference/sunkcluster-reference))
and CoreWeave's operators build the Node Pools, NodeSets, Slurm control
plane, accounting database and its credentials. Provisioning therefore
renders **no** database password: SUNK 8.x derives it
([Slurm parameter reference](https://docs.coreweave.com/products/sunk/reference/slurm-parameters),
`accounting.database.existingSecret`), and Self-Service has no field for
one. SUNK Standard (two Helm charts) is not supported.

```python
SunkSettings(
    cluster_name="ccai-slurm",
    nodes=[SunkNodeGroup(name="control-plane", instance_type="cd-gp-a192-genoa",
                         count=2, control_plane=True),
           SunkNodeGroup(name="gpu", instance_type="gd-8xh100ib-i128", count=4)],
    login_groups=["slurm-users"],
    restd_url="https://slurm-rest.example.net",   # reachable slurmrestd
    slurm_user="ccai",                             # jobs run as this user
    # jwt_token=...           caller-minted token, or (default) a token minted
    # jwt_secret_name=...     from the signing key in <cluster>-jwt-secret/jwt.key
    # scim_token=...          stored in <cluster>-nsscache-scim-secret
)
```

`apply`:

1. ensures the namespace, then (with `scim_token`) the run-labelled
   `<cluster>-nsscache-scim-secret` Secret (key `nsscache-scim-auth-token`);
2. refuses when another SunkCluster is active in the CKS cluster (one at a
   time) or a same-named one lacks the run label, then creates the
   run-labelled SunkCluster with `spec.features.restd.enabled: true`;
3. waits for its `Ready` condition: `completion_timeout` /
   `completion_interval` of an `AspectsKubernetes` passed to `apply`
   (default `DEFAULT_SUNK_ASPECTS`: 3600 s / 30 s; a new cluster takes up to
   about 40 minutes). Only `ValidationSucceeded` with reason `Error` (the
   documented refusal) fails at once; a timeout names the pending
   conditions;
4. submits each `WorkloadJob` through slurmrestd
   (`POST /slurm/v0.0.44/job/submit`, [Slurm REST API](https://slurm.schedmd.com/rest_api.html))
   with `X-SLURM-USER-NAME` / `X-SLURM-USER-TOKEN`; the token is an HS256
   JWT ([Slurm JWT](https://slurm.schedmd.com/jwt.html)). The script runs
   `srun --container-image=<image> <command>` (Pyxis). Each job is reported
   as a `SlurmJob` resource (`venue_id` = Slurm job id, attributes
   `job_id`, `job_state`, `submitted`, `listed_by_slurmctld`). The submit is
   sent once. Every submitted job id is recorded at once in the
   run-labelled ConfigMap `<cluster>-ccai-slurm-jobs`; a re-apply never
   submits a recorded job again, even after slurmctld has forgotten it
   (`MinJobAge`, 300 s by default). A same-named ConfigMap without the run
   label is a conflict.

**slurmrestd must be exposed by the caller.** In SUNK it runs as an
in-cluster Service (likely ClusterIP, plain HTTP); the docs do not say how
to reach it from outside. Expose it over https (ingress with TLS, an
authenticated proxy, or a port-forward behind TLS) and pass that URL as
`restd_url`; it is required whenever the spec declares jobs. `restd_url`
must be `https` unless `allow_insecure_http=True` (the token would cross the
network in clear text). A caller `jwt_token` must be a compact JWT (three
base64url segments, no whitespace).

`plan` reports the Secret, SunkCluster, job record and jobs; same-named
objects without the run label raise the same `CwConflictError` as apply.
slurmrestd (and the cluster's signing key) is consulted only for the run's
own Ready SunkCluster; otherwise unrecorded jobs are CREATE (pending).

SunkCluster, ConfigMap and Secret calls use
`KubernetesClient.api_client.request` because interop-kubernetes 1.4.0 has
no Secret or custom-object primitive.

`destroy` deletes the SunkCluster, the job record ConfigMap and the SCIM
Secret only when they carry the run's label (absent objects are already
destroyed; the operator's JWT Secret is never touched). After deleting the
SunkCluster it polls until the object is gone (`completion_timeout` /
`completion_interval`); a timeout is a destroy-sweep failure
(`ProvisioningDestroyError`) and the namespace is then kept. Otherwise the
namespace is deleted if the run owns it. SunkClusters being deleted do not
count as "another active SunkCluster", and apply waits out the run's own
deleting SunkCluster before creating it again.

Upgrading from a release before 1.8.0: the old in-venue bundle (`sunk-mysql`
StatefulSet, `sunk-slurmctld` Deployment, `sunk-slurmd` DaemonSet) is no
longer rendered, planned or applied, but `destroy` of a `sub_mode="sunk"`
spec (with or without `SunkSettings`) still deletes those objects when they
carry the run's label, and `inventory` still lists them, so nothing an older
release created is stranded. A `sub_mode="sunk"` spec without
`SunkSettings` is refused by `validate`, `plan` and `apply`. `inventory` lists the run's SunkCluster (with
its `ready` state) and SCIM Secret.

Tokens, keys and passwords never appear in logs, errors, plans, results or
`repr`.

## See also

- [cloud-resource-model](../../../../../../specs/cloud-resource-model/design.md)
- [cloud-provisioner-lifecycle](../../../../../../specs/cloud-provisioner-lifecycle/design.md)
- [workload-venue-model](../../../../../../specs/workload-venue-model/design.md)
- [vpn-join-spec](../../../../../../specs/vpn-join-spec/design.md)
- `codecraftai-interop-coreweave` — the CoreWeave control-plane client
- `codecraftai-interop-kubernetes` — the Kubernetes interop client
