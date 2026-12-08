# Design — CoreWeave Workload Provisioner

## Overview

`CoreweaveWorkloadProvisioner` is a **`WorkloadProvisioner`** (PLAN §7.2),
not a `CloudProvisioner`.  The unit of provisioning is a Kubernetes workload
graph (Deployments / StatefulSets / Jobs / Services / Ingresses / PVCs), not
a VM.  The provisioner composes two interop clients:

1. `codecraftai-interop-coreweave` — minimal client that authenticates with a
   `CoreweaveApiCredential`, mints a kubeconfig (TTL-managed), enumerates
   node pools, and exposes CoreWeave-specific machine type metadata.
2. `codecraftai-interop-kubernetes` — the official K8s Python client wrapped in
   the ccai Aspects pattern (IMPLEMENTATION-PLAN §1.17).  All actual
   resource calls go here.

PLAN §7.6 commits CoreWeave to the "mint kubeconfig, chain to K8s" auth flow.
The CoreWeave client never makes resource calls — only the K8s client does.

A separate sibling, `CoreweaveCloudProvisioner` (a regular `CloudProvisioner`
for raw-VM workloads), is out of scope for this spec; see PLAN §7.3.

See Also:
- [cloud-resource-model](../cloud-resource-model/design.md)
- [cloud-provisioner-lifecycle](../cloud-provisioner-lifecycle/design.md)
- [workload-venue-model](../workload-venue-model/design.md)
- [vpn-join-spec](../vpn-join-spec/design.md)
- `codecraftai-interop-coreweave/Agents.md`
- `codecraftai-interop-kubernetes/specs/kubernetes-client/design.md`

---

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│                    ProvisioningEngine                        │
└──────────────────────────┬───────────────────────────────────┘
                           │ workload spec
                           ▼
┌──────────────────────────────────────────────────────────────┐
│              CoreweaveWorkloadProvisioner                    │
│  provisioning/venues/coreweave/coreweaveworkloadprov...py    │
└────┬──────────────────┬─────────────────┬──────────────────┘
     │                  │                 │
     ▼                  ▼                 ▼
┌────────────┐ ┌────────────────┐  ┌──────────────────────────┐
│CwNodePool  │ │CwLabelTrans    │  │CwManifestRenderer        │
│selector    │ │ neutral↔labels │  │ Deployment/Job/Sunk Slurm│
└────────────┘ └────────────────┘  └──────────────────────────┘
     │                                       │
     ▼                                       ▼
┌──────────────────────────┐    ┌──────────────────────────────┐
│ CoreweaveClient          │    │ KubernetesClient             │
│ codecraftai-interop-coreweave│   │ codecraftai-interop-kubernetes  │
│  mint_kubeconfig         │    │  apply_manifest / get / ...  │
└──────────────────────────┘    └──────────────────────────────┘
```

Call paths used by `apply`:

- CoreWeave: `mint_kubeconfig(ttl=aspects.kubeconfig_ttl)` once per run.
- K8s interop, per resource: `get_namespace` / `create_namespace`,
  `apply_manifest(yaml_dict, aspects)` for ServiceAccount / Secret / PVC /
  Deployment / StatefulSet / Service / Ingress.
- For SUNK (`sub_mode="sunk"` with `SunkSettings`, D80): see "SUNK
  Self-Service" below.

---

## Mapping Table

| Neutral model | CoreWeave / K8s primitive | Notes |
| --- | --- | --- |
| `WorkloadVenue` | kubeconfig context | minted by the CoreWeave client. |
| `WorkloadCluster.node_pools` | per-pool `nodeSelector`/affinity | resolver per `CwNodePoolSelector`. |
| `WorkloadJob` | K8s Job | `restart_policy` honoured. |
| `WorkloadService` | K8s Deployment + Service (+ Ingress when public). |
| `CloudAcceleratorSpec(GPU)` | container `resources.limits["nvidia.com/gpu"]` + node selector. |
| `CloudInterconnect(INFINIBAND_*)` | IB-fabric affinity label + RDMA device plugin requests. |
| `CloudSharedFilesystem(VAST/WEKA, existing_id)` | PVC bound to existing CSI volume. |
| `CloudImage` | container `image` field | family/version → image URL via resolver. |
| `VPNJoinSpec` | sidecar `tailscale` container in Pod, OR subnet-router DaemonSet. |
| Tags | K8s labels (sanitised) | round-trip identity for conformant inputs. |
| `sub_mode="sunk"` + `SunkSettings` | SUNK Self-Service `SunkCluster` CR (+ run SCIM Secret); `WorkloadJob` → Slurm batch job via slurmrestd. |

---

## Module Layout

```
source/packages/ccai/provisioning/venues/coreweave/
├── __init__.py
├── coreweaveworkloadprovisioner.py
├── cwnodepoolselector.py        # accelerator → node pool selector
├── cwlabeltranslator.py
├── cwmanifestrenderer.py        # Deployment/Job/Service/Ingress YAML
├── cwsunkrenderer.py            # SunkCluster CR, SCIM Secret, Slurm job bodies
├── cwsunksettings.py            # SunkSettings / SunkNodeGroup + validation
├── cwsunkkubeapi.py             # SunkCluster + Secret calls (api_client.request)
├── cwslurmrest.py               # slurmrestd client + HS256 JWT minting
├── cwvpnsidecar.py              # tailscale sidecar / subnet router renderer
├── cwplanbuilder.py
├── cwapplystages.py
├── cwdestroystages.py
├── cwinventory.py
└── cwerrors.py
```

---

## SUNK Self-Service (D80)

Sources: SunkCluster reference
(https://docs.coreweave.com/products/sunk/reference/sunkcluster-reference),
Create a SUNK Self-Service cluster, Choose a SUNK operation mode, SUNK
cluster lifecycle and reconciliation, Slurm parameter reference, SUNK 8.0
release note (all under https://docs.coreweave.com/products/sunk/), Slurm
REST API (https://slurm.schedmd.com/rest_api.html) and JWT
(https://slurm.schedmd.com/jwt.html).

- Mode: SUNK Self-Service, which CoreWeave recommends for a new cluster on
  CKS. One `SunkCluster` custom resource is applied; CoreWeave's operators
  create the Node Pools, NodeSets, `SlurmCluster`, accounting database
  (`CWDBCluster`), munge and JWT secrets. SUNK Standard needs two Helm
  charts and is out of scope (provisioning runs no Helm).
- No database password is rendered or generated: in SUNK 8.x the operator
  derives the accounting database credentials (`accounting.database.
  existingSecret`: "For moco/cwdb: auto-derived if not set"), and
  Self-Service has no field for one. The old in-venue bundle (MySQL
  StatefulSet, "slurmctld" Deployment, "slurmd" DaemonSet) was not SUNK and
  is removed (D81); destroy still deletes `sunk-slurmd` / `sunk-slurmctld` /
  `sunk-mysql` objects labelled for the run, so runs applied before 1.8.0
  are not stranded. `sub_mode="sunk"` without `SunkSettings` is refused at
  validate, plan and apply.
- Apply: Namespace → optional `<cluster>-nsscache-scim-secret` (key
  `nsscache-scim-auth-token`, run label) → refuse when another SunkCluster
  is active in the cluster ("Only one SunkCluster can be active in a
  cluster at a time") → create the SunkCluster (run label,
  `spec.features.restd.enabled: true`) → poll `status.conditions` until
  `Ready` is `True` (only `ValidationSucceeded` reason `Error` fails at once; timeout =
  `completion_timeout`, poll = `completion_interval`, default
  `DEFAULT_SUNK_ASPECTS` 3600 s / 30 s since a new cluster takes up to ~40
  minutes) → submit jobs.
- Job submission: `POST <restd_url>/slurm/<ver>/job/submit` with
  `X-SLURM-USER-NAME` / `X-SLURM-USER-TOKEN` (default data_parser
  `v0.0.44`, the version SUNK's own `rest.args` example pins). The token is
  the caller's `jwt_token` or an HS256 JWT (`iat`, `exp`, `sun`) minted from
  the cluster's signing key (Secret `jwt_secret_name`, default
  `<cluster>-jwt-secret`, key `jwt.key`). Body: Pyxis `srun
  --container-image=<image> <command>` script, `name`, `environment`,
  `current_working_directory`, `nodes`, `tres_per_node=gres/gpu=N`,
  `comment=codecraftai-run-id=<run>`. Each submitted id is recorded at once
  in the run-labelled ConfigMap `<cluster>-ccai-slurm-jobs` (PUT with the
  read resourceVersion); a re-apply never resubmits a recorded job, also
  after slurmctld forgot it (MinJobAge); unrecorded jobs slurmctld lists
  with the run's comment are adopted into the record. slurmrestd must be
  exposed by the caller over https (it is an in-cluster Service).
- Plan raises the same conflicts as apply and touches slurmrestd / the
  signing key only for the run's own Ready SunkCluster. The submit is sent once; reads retry
  connection failures up to `max_attempts`. `restd_url` must be https unless
  `allow_insecure_http=True` (D2 opt-out).
- SunkCluster and Secret calls go through `KubernetesClient.api_client.
  request` (restclient-kubernetes) because interop-kubernetes 1.4.0 has no
  Secret or custom-object primitive (proposed for interop-kubernetes).
- Destroy: delete the SunkCluster, the job record and the SCIM Secret only
  when labelled for the run (absent = destroyed; swept with DestroySweep);
  poll the SunkCluster until 404 within `completion_timeout` (timeout = sweep
  failure, namespace kept); the operator-owned JWT Secret is never touched.
  SunkClusters with a deletionTimestamp are not "active"; apply waits out
  the run's own deleting SunkCluster. Deleting the SunkCluster hands the teardown of its Node Pools and
  the jobs in it to the operators.
- Secrets: never logged, never in an error message, a plan, a result or a
  repr; a Secret-create error drops the API response body; a slurmrestd
  connection error is raised without the requests exception (whose request
  holds the token).

---

## Idempotency

The K8s interop's `apply_manifest` is server-side apply (or
`create-or-replace`) and is idempotent at the API level.  Re-applying an
unchanged manifest is a SKIP.  The provisioner adds the `codecraftai-run-id`
label to every resource and queries by it during plan/inventory.  Kubeconfig
freshness is re-checked at each call and re-minted if expired.

---

## Testing Strategy

- `MockKubernetesClient` returns deterministic resource records keyed on
  `(kind, namespace, name)`.
- `MockCoreweaveClient` returns a deterministic kubeconfig + node-pool
  catalog.
- Property tests: idempotent apply, inverse destroy, label round-trip
  identity for conformant inputs.
- Sunk Slurm branch tested separately — the legacy-object destroy and
  inventory (test_sunk.py); the SUNK Self-Service path (test_sunk_cluster.py) against a
  fake Kubernetes REST client and a fake slurmrestd: render content, Secret
  labelling, readiness timeout, submission success/failure, destroy and
  secrets absent from logs/errors/results.
- VPN sidecar vs. subnet-router rendering is table-driven.
- Live runs gated by `RUN_LIVE_COREWEAVE=1` (incurs GPU charges).
