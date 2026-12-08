# Nebius Cloud Venue

`NebiusCloudProvisioner` realises the neutral provisioning resource model on
the Nebius IaaS GPU cloud.  Nebius offers conventional IaaS primitives plus
InfiniBand-enabled placement groups (GPU Clusters) and a native shared
filesystem service suited to distributed-training workloads.

## Cross-references

- Neutral resource model — [`cloud-resource-model`](../../../../../../specs/cloud-resource-model/design.md)
- Provisioner lifecycle — [`cloud-provisioner-lifecycle`](../../../../../../specs/cloud-provisioner-lifecycle/design.md)
- VPN cloud-init injection — [`vpn-join-spec`](../../../../../../specs/vpn-join-spec/design.md)
- Nebius REST client — `codecraftai-restclient-nebius` 2.x (`ccai.restclient.nebius.nebiusclient.NebiusClient`)

## Mapping table

The venue targets `codecraftai-restclient-nebius` 2.x, which follows the
public Nebius AI Cloud API (github.com/nebius/api, api.nebius.cloud).

| Neutral model | Nebius primitive | Notes |
| --- | --- | --- |
| `NebiusSpec.parent_id` | project | the apex parent id anchoring every resource. |
| `CloudNetwork` | network + private pool | `cidr` becomes the pool CIDR; run-scoped name. |
| `CloudSubnet` | subnet | `cidr` from the network's pool; `zone` is not sent (Nebius subnets have no zone); run-scoped name, unique per project (a neutral name used twice is refused). |
| `CloudSecurityGroup` | security group + `SecurityRule` resources | at most 8 ports and 8 strict IPv4 CIDRs per rule; port ranges become port lists; `all`/`icmp` rules must cover every port; no ICMPv6; run-scoped name, unique per project. |
| `CloudInstance.security_groups` | `networkInterfaces[0].securityGroups` | set at launch; corrected on re-apply with `vms.set_security_groups` (MYT-227). |
| `CloudKeyPair` | client-held SSH key | Nebius has no SSH-key service; the client writes the key into cloud-config `ssh_authorized_keys`. |
| `CloudImage` | latest image of a family | `ubuntu` + `24.04` → `ubuntu24.04-driverless` (`-cuda12` with accelerators); a family with a digit is used verbatim; `owner` names a private family's project. |
| `CloudInstance` | instance | `size`/`accelerators` → platform/preset; boot disk managed by the instance; `public_ip` honoured. |
| `CloudInterconnect(INFINIBAND_*)` | GPU cluster | grouped by `placement_group`; `NebiusSpec.infiniband_fabric` sets the fabric. |
| `CloudStorageVolume` | disk | size in GiB; created before the instances and attached in the launch request (READ_WRITE); a disk an existing instance lacks is attached on re-apply. |
| `CloudSharedFilesystem(existing_id)` | existing filesystem attached to instances | attach-only; no mount targets on Nebius: a new instance gets the filesystem in the launch request (READ_WRITE, mount tag from the name, never stopped); cloud-init writes the `virtiofs` fstab line. Read-only mounts are refused. See "Filesystems on existing instances". |
| `CloudObjectBucket` | — | rejected at validate (no v1 client surface). |
| `CloudLoadBalancer` | — | rejected at validate (unsupported in v1). |
| `CloudDnsRecord` | — | deferred to v1.5 — emitted as a SKIP in plan. |
| `VPNJoinSpec` | cloud-init user data | M6 `render_cloud_init` cloud-init document. |
| Tags | Nebius labels dict | round-trip identity for conformant inputs. |

## Lifecycle

- **validate** — anchors every resource to a `parent_id`, enforces
  subnet/network CIDR containment, rejects load balancers, object buckets,
  and provision-intent shared filesystems, checks IB-platform eligibility,
  and reports what the Nebius API cannot express (security-rule limits,
  instance groups of another network, read-only or dangling filesystem
  mounts, cloud-config that already sets `ssh_authorized_keys` next to a key
  pair).  `apply` runs the same static checks before creating anything.
- **plan** — lists resources filtered by the `codecraftai-run-id` label and
  emits CREATE / SKIP / UPDATE-by-recreate actions, and an UPDATE
  (`diff["attach_filesystems"]`) for an existing instance that lacks a
  filesystem.
- **apply** — image lookup → network → subnet → security groups and rules →
  SSH keys → GPU cluster → disks → instances (with their disks and
  filesystems) → opted-in filesystem attach on existing instances.
  Idempotent: a re-apply makes no mutating create calls.
  UPDATE-by-recreate actions are gated on `aspects.confirm`.  Client calls
  use an `AspectsNebius` given directly or as `aspects.runner_aspects`, else
  the client's defaults.
- **destroy** — reverses the apply order, touching only run-labelled
  resources; the security groups' rules are removed before any group is
  deleted; invokes `IVPNControlPlane.delete_device` for every VPN-joined
  instance.
- **inventory** — enumerates run-id-labelled resources as
  `ProvisionedResource` records; the apply inventory is persisted under
  `.output/provisioning/<runid>/nebius-inventory.json`.

## Filesystems on existing instances

Nebius attaches a shared filesystem only to a stopped instance
(docs.nebius.com/compute/storage/use).  When a re-apply adds a filesystem to
an instance that already exists, `plan` shows an UPDATE for it and `apply`
refuses before changing anything.  Set
`NebiusSpec(stop_vms_to_attach_filesystems=True)` (and `aspects.confirm`) to
allow the stop, attach and start (the client's `stop_if_running=True`); it is
off by default, and recreating the instance is the alternative.

## Credentials

The venue takes a ready `NebiusClient`; credentials are the client's.
`ccai.credentials.NebiusServiceAccountCredential` has two forms:

- `token` only: a static IAM access token sent as-is (no exchange); it
  expires and is not refreshed.
- `service_account_id` + `public_key_id` + `private_key` (all three): a
  service-account authorized key, exchanged for short-lived access tokens
  (docs.nebius.com/rest-api/authentication).

Neither form appears in the venue's logs or errors.

## Live integration tests

The example-based and property tests run against an in-memory
`MockNebiusClient`, which mirrors the corrected client's api groups.  Live runs are gated by the `RUN_LIVE_NEBIUS=1`
environment variable; `NEBIUS_SA_TOKEN` is then a static IAM access token
(the token-only credential form) and `NEBIUS_PARENT_ID` the project id.
