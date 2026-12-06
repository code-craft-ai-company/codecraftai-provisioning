# VSphere Venue Provisioner

`VSphereCloudProvisioner` realises the neutral cloud-resource model on
VMware vSphere / vCenter through the rebuilt `VSphereClient` in
[`codecraftai-interop-vsphere`](../../../../../../../codecraftai-interop-vsphere).

## Lifecycle

The venue implements the five-verb `CloudProvisioner` contract from
[`cloud-provisioner-lifecycle`](../../../../../specs/cloud-provisioner-lifecycle/design.md):
`validate` / `plan` / `apply` / `destroy` / `inventory`.  Every method
accepts `Aspects`; every long-running vCenter task is awaited through the
task handle's `wait(aspects=...)` inside the `VSphereOps` facade.

## Neutral model mapping

| Neutral model | vSphere realisation |
| --- | --- |
| `CloudNetwork` | Distributed Virtual Switch (reused by name) |
| `CloudSubnet` | Distributed Port Group carrying a VLAN id |
| `CloudSecurityGroup` | NSX-T SG when NSX is present; otherwise out of scope (M14) |
| `CloudKeyPair` | injected into guest-customisation cloud-init `users:` |
| `CloudImage` | Content Library item (tag lookup) or folder VM template |
| `CloudInstance` | VM — Content Library clone or `VmCreateSpec` build |
| `CloudStorageVolume` | virtual disk on a `find_datastore_with_free_gb` datastore |
| `CloudObjectBucket` | **validate-error** — no native object storage |
| `CloudLoadBalancer` | **validate-error** when NSX is absent |
| `CloudInterconnect` (kind != NONE) | **validate-error** — no HPC fabric |
| `CloudSharedFilesystem` (managed) | **validate-error** unless `existing_id` (NFS attach) |
| `CloudDnsRecord` | **validate-error** — vCenter has no DNS authority |
| `VPNJoinSpec` | Tailscale bootstrap via guest-customisation cloud-init |
| tags | vSphere Categories + Tags (round-trip identity) |

## Run ownership

`apply` ensures the tag category `codecraftai-run-id` (cardinality
`SINGLE`, attachable to `VirtualMachine`) and a tag named after the run id,
and attaches that tag to every VM the run creates.  `destroy` and
`inventory` find the run's VMs by the tag, so they work for a provisioner
constructed with `spec=None`.  `destroy` deletes only tagged VMs; when the
run has no tag there is nothing to delete.  The tag itself is deleted only
after every VM delete succeeded, so a failed destroy can be retried.

A VM named like one of the run's VMs (`<run-id>-<name>`) but without the
tag, such as a VM created by a version before run tagging, is never deleted
by name: `apply` reuses it without tagging it and `destroy` leaves it in
place, and both log a warning naming it.

## See also

- [cloud-resource-model](../../../../../specs/cloud-resource-model/design.md)
- [cloud-provisioner-lifecycle](../../../../../specs/cloud-provisioner-lifecycle/design.md)
- [vpn-join-spec](../../../../../specs/vpn-join-spec/design.md)
- `codecraftai-interop-vsphere` — the vSphere REST client this venue consumes
