# Tasks — CoreWeave Workload Provisioner

## Scaffolding

- [x] 1. Create `provisioning/venues/coreweave/` tree per `design.md`.
- [x] 2. Add `codecraftai-interop-coreweave` + `codecraftai-interop-kubernetes`
  deps.
- [x] 3. Declare `CwValidationError`, `CwKubeconfigError`,
  `ConfirmationRequiredError` in `cwerrors.py`.

## Selectors and Renderers

- [x] 4. Implement `CwNodePoolSelector.match(accel_spec, interconnect)`
  consulting CoreWeave node-pool metadata.
- [x] 5. Implement `CwLabelTranslator.to_k8s(neutral_tags)` /
  `from_k8s(d)` with round-trip identity for conformant inputs.
- [x] 6. Implement `CwManifestRenderer.render(workload_spec, run_id)` for
  Deployments, StatefulSets, Jobs, Services, Ingresses, Secrets, PVCs.
- [x] 7. Implement `CwSunkRenderer.render(workload_spec, run_id)` for the
  Sunk Slurm-on-K8s manifest bundle. (superseded by task 27; the bundle was
  removed in D81)
- [x] 8. Implement `CwVpnSidecar.render(vpn_join, pod_template)` and the
  alternative `render_subnet_router_daemonset(vpn_join)`.

## Validate / Plan / Apply / Destroy / Inventory

- [x] 9. Implement `CoreweaveWorkloadProvisioner.validate(spec, aspects)`
  including credential presence check, node-pool resolution, Sunk-mode
  gating, and SLURM/RAY/NOMAD enumerant rejection.
- [x] 10. Implement `CwPlanBuilder.plan(spec, aspects)` mintng kubeconfig
  via `aspects.kubeconfig_ttl`.
- [x] 11. Implement `CwApplyStages.apply_namespace_and_rbac`.
- [x] 12. Implement `CwApplyStages.apply_storage_pvcs` for shared-FS CSI
  bindings.
- [x] 13. Implement `CwApplyStages.apply_workloads` rendering manifests and
  delegating to the K8s interop's `apply_manifest`.
- [x] 14. Inject VPN sidecar / subnet-router DaemonSet when `vpn_join` set.
- [x] 15. Implement `CwDestroyStages.destroy(spec, aspects)` in reverse
  dependency order, calling `IVPNControlPlane.delete_device` for every
  registered VPN device.
- [x] 16. Implement `CwInventory.list_run(spec, aspects)` enumerating
  run-id-labelled K8s resources.
- [x] 17. Persist inventory under
  `.output/provisioning/<runid>/coreweave-inventory.json`.

## Property tests (hypothesis)

- [x] 18. `test_apply_idempotent`.
- [x] 19. `test_destroy_is_inverse_of_apply`.
- [x] 20. `test_label_round_trip_identity_for_conformant_inputs`.
- [x] 21. `test_sunk_manifest_bundle_content_hash_deterministic`. (D81:
  now `test_sunk_cluster_render_is_deterministic`)
- [x] 22. `test_vpn_sidecar_vs_subnet_router_branch`.
- [x] 23. `test_validate_rejects_slurm_ray_nomad_without_sunk`.

## SUNK Self-Service (D80)

- [x] 26. `SunkSettings` / `SunkNodeGroup` with documented SunkCluster rules.
- [x] 27. Render the `SunkCluster` CR and the run's SCIM token Secret.
- [x] 28. Apply: ownership/one-cluster checks, readiness wait (Aspects),
  slurmrestd submission with a JWT, job ids/states in the result.
- [x] 29. Destroy and inventory of the SunkCluster and Secret.
- [x] 30. `test_sunk_cluster.py` with fakes.
- [x] 32. Remove the legacy in-venue bundle; keep deleting its run-labelled
  objects on destroy (D81).
- [ ] 31. Run against a real CoreWeave SUNK Self-Service cluster (needs an
  account).

## Integration tests (gated)

- [ ] 24. `RUN_LIVE_COREWEAVE=1` end-to-end against a sandbox project. (deferred: live-integration end-to-end test gated on real hardware/account)

## Documentation

- [x] 25. Author `provisioning/venues/coreweave/README.md` cross-linking
  the resource model, lifecycle, workload-venue model, vpn-join, and the
  CoreWeave + Kubernetes interop specs.
