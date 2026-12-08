"""
    .. module:: provisioningengine
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Eight-stage provisioning pipeline driver.

    The engine drives the same five-verb lifecycle (validate / plan / apply /
    destroy / inventory) over every registered CloudProvisioner in a fixed
    stage order:

        1. LOAD_VALIDATE
        2. PLAN
        3. APPLY_NETWORKING
        4. APPLY_COMPUTE
        5. APPLY_DNS_AND_STORAGE_AND_LB
        6. BOOTSTRAP_VPN
        7. VERIFY
        8. EMIT_LANDSCAPE_INVENTORY

    Within a stage, the engine respects the resource dependency graph's
    topological sort (Kahn's algorithm, stable tiebreaker).  Cycles raise
    SchemaSemanticError listing the offending nodes.

    Dry-run halts at the end of PLAN and returns a MultiVenueProvisioningPlan.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import datetime
import logging
import os
import uuid

from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from ccai.interfaces.pythonenvspec import PythonEnvironmentSpec
from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.schemavalidationerror import SchemaValidationError
from ccai.provisioning.model.cloud.cloudprovisioner import CloudProvisioner
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan
from ccai.provisioning.model.cloud.provisioningresult import (
    ProvisioningResult
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.cloudinit.bootstrapsecrets import (
    BootstrapSecrets, bind_bootstrap_secrets
)
from ccai.provisioning.model.vpn.twingatejoin import (
    CONTROL_PLANE_RESOURCE_KINDS
)
from ccai.provisioning.model.pythonenv.indexcredentialresolver import (
    collect_bootstrap_secrets
)
from ccai.provisioning.cloudprovisionerregistry import (
    CloudProvisionerRegistry
)
from ccai.provisioning.dependencygraph import (
    build_dependency_graph, DependencyGraph
)
from ccai.provisioning.pipelineplan import (
    PipelinePlan, MultiVenueProvisioningPlan
)
from ccai.provisioning.pipelinestage import PipelineStage
from ccai.provisioning.provisioningapplyerror import (
    ProvisioningApplyError
)
from ccai.provisioning.provisioningverifyerror import (
    ProvisioningVerifyError
)
from ccai.provisioning.state.provisioningstatestore import (
    ProvisioningStateStore
)
from ccai.provisioning.state.runstate import RunState
from ccai.provisioning.state.runstatus import RunStatus
from ccai.provisioning.landscape.landscapeemitter import LandscapeEmitter
from ccai.provisioning.preemption.preemptionhandler import (
    handle_preemption
)
from ccai.provisioning.venues.destroysweep import DestroySweep


logger = logging.getLogger(__name__)


class _EnvironmentHolder:
    """
        Minimal stand-in for a CloudInstance that only carries the
        ``python_environments`` slot, used when a spec entry is too thin to
        promote to a full CloudInstance.
    """

    def __init__(self, *, python_environments: List[PythonEnvironmentSpec]) -> None:
        self.python_environments: List[PythonEnvironmentSpec] = python_environments
        return


class ProvisioningEngine:
    """
        Eight-stage venue-agnostic provisioning pipeline driver.

        The engine owns no venue-specific knowledge; venues land in M7+
        through CloudProvisionerRegistry registrations made by callers.
    """

    def __init__(self, *, spec: Dict[str, Any],
                 registry: CloudProvisionerRegistry,
                 runid: Optional[str] = None,
                 state_store: Optional[ProvisioningStateStore] = None,
                 control_planes: Optional[Dict[str, Any]] = None,
                 credential_lookup: Optional[Callable[[str], Any]] = None
                 ) -> None:
        """
            Construct a ProvisioningEngine.

            :param spec: Normalised spec dict.
            :param registry: CloudProvisionerRegistry of venue provisioners.
            :param runid: Optional run identifier (UUID4 minted if missing).
            :param state_store: Optional ProvisioningStateStore for
                                persistence; the engine omits persistence
                                when None.
            :param control_planes: Optional VPN control-plane registry.
            :param credential_lookup: Optional callable mapping a
                                      credential-vault reference to a
                                      credential object (typically
                                      ``CredentialManager.lookup_credential``).
                                      Required only when a Python environment
                                      names an ``index_credential``; the
                                      engine resolves every such reference
                                      once at LOAD_VALIDATE and binds the
                                      result for the apply stages so venue
                                      renderers never touch the vault.
        """
        if spec is None:
            raise SchemaValidationError("spec must not be None.")
        if registry is None or len(registry) == 0:
            raise SchemaValidationError(
                "registry must contain at least one provisioner."
            )

        self._spec: Dict[str, Any] = spec
        self._registry: CloudProvisionerRegistry = registry
        self._runid: str = runid if runid is not None else str(uuid.uuid4())
        self._state_store: Optional[ProvisioningStateStore] = state_store
        self._control_planes: Dict[str, Any] = (
            control_planes if control_planes is not None else {}
        )
        self._credential_lookup: Optional[Callable[[str], Any]] = credential_lookup
        self._bootstrap_secrets: Optional[BootstrapSecrets] = None

        self._dependency_graph: DependencyGraph = build_dependency_graph(
            spec=spec
        )
        self._topo_order: List[Tuple[str, str]] = (
            self._dependency_graph.topological_sort()
        )

        self._results: Dict[str, ProvisioningResult] = {}
        self._inventory: Dict[str, List[ProvisionedResource]] = {}
        self._plan: Optional[PipelinePlan] = None
        self._landscape: Optional[Dict[str, Any]] = None

        # One venue apply() per engine apply (MYT-074): the result is
        # partitioned across the three apply stages.
        self._venue_apply_cache: Dict[str, ProvisioningResult] = {}

        return

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def runid(self) -> str:
        """
            Return the run identifier.

            :returns: The runid string.
        """
        rtnval = self._runid
        return rtnval

    @property
    def topological_order(self) -> List[Tuple[str, str]]:
        """
            Return the cached topological order.

            :returns: List of (kind, name).
        """
        rtnval = self._topo_order
        return rtnval

    @property
    def dependency_graph(self) -> DependencyGraph:
        """
            Return the cached DependencyGraph.

            :returns: The DependencyGraph.
        """
        rtnval = self._dependency_graph
        return rtnval

    @property
    def landscape(self) -> Optional[Dict[str, Any]]:
        """
            Return the last-emitted landscape dict, if any.

            :returns: Landscape dict or None.
        """
        rtnval = self._landscape
        return rtnval

    # ------------------------------------------------------------------
    # Public verbs
    # ------------------------------------------------------------------

    @classmethod
    def from_spec_file(cls, *, path: str,
                       registry: CloudProvisionerRegistry,
                       runid: Optional[str] = None,
                       state_store: Optional[ProvisioningStateStore] = None,
                       control_planes: Optional[Dict[str, Any]] = None,
                       credential_lookup: Optional[Callable[[str], Any]] = None
                       ) -> "ProvisioningEngine":
        """
            Construct an engine from a YAML spec file.

            :param path: Path to the YAML spec.
            :param registry: A populated CloudProvisionerRegistry.
            :param runid: Optional runid override.
            :param state_store: Optional state store.
            :param control_planes: Optional VPN control planes.
            :param credential_lookup: Optional credential-vault lookup.

            :returns: A configured ProvisioningEngine.
        """
        with open(path, "r") as fh:
            data = yaml.safe_load(fh)
        rtnval = cls(spec=data, registry=registry, runid=runid,
                     state_store=state_store,
                     control_planes=control_planes,
                     credential_lookup=credential_lookup)
        return rtnval

    def validate(self, *, aspects: ProvisioningAspects) -> None:
        """
            Run the LOAD_VALIDATE stage against every venue.

            :param aspects: ProvisioningAspects.
            :raises: SchemaSemanticError
        """
        self._seed_runid(aspects=aspects)
        self._log_stage(stage=PipelineStage.LOAD_VALIDATE, event="enter")
        self._resolve_bootstrap_secrets()
        for venue_name, provisioner in self._registry.items():
            provisioner.validate(aspects=aspects)
        self._log_stage(stage=PipelineStage.LOAD_VALIDATE, event="exit")
        return

    def _resolve_bootstrap_secrets(self) -> BootstrapSecrets:
        """
            Resolve every ``index_credential`` named by the spec's Python
            environments through the configured lookup, once per run.

            :returns: The resolved :class:`BootstrapSecrets` (empty when
                      nothing names a credential).

            :raises: SchemaSemanticError when a credential is named but no
                     lookup was configured, or a reference does not resolve
                     to an index-capable credential.
        """
        if self._bootstrap_secrets is not None:
            rtnval = self._bootstrap_secrets
            return rtnval

        holders: List[Any] = []
        for entry in self._spec.get("instances", []):
            if isinstance(entry, CloudInstance):
                holders.append(entry)
                continue
            if not isinstance(entry, dict):
                continue
            payload = entry.get("python_environments", None)
            if payload is None:
                continue
            environments: List[PythonEnvironmentSpec] = []
            for item in payload:
                if isinstance(item, PythonEnvironmentSpec):
                    environments.append(item)
                else:
                    environments.append(PythonEnvironmentSpec.from_dict(item))
            holders.append(_EnvironmentHolder(python_environments=environments))

        named = [
            spec.index_credential
            for holder in holders
            for spec in (holder.python_environments or [])
            if spec.index_credential is not None
        ]
        if len(named) > 0 and self._credential_lookup is None:
            err_msg_lines = ["Python environments name an index_credential but the "
                             "engine has no credential_lookup configured."]
            err_msg_lines.append("INDEX_CREDENTIALS: {}".format(sorted(set(named))))
            err_msg = os.linesep.join(err_msg_lines)
            raise SchemaSemanticError(err_msg)

        if len(named) == 0:
            secrets = BootstrapSecrets()
        else:
            secrets = collect_bootstrap_secrets(
                instances=holders, credential_lookup=self._credential_lookup,
            )
        self._bootstrap_secrets = secrets
        rtnval = secrets
        return rtnval

    def plan(self, *,
             aspects: ProvisioningAspects) -> MultiVenueProvisioningPlan:
        """
            Run LOAD_VALIDATE then PLAN and return the aggregate plan.

            When ``aspects.dry_run`` is True the engine halts here (the
            apply/bootstrap/verify/emit stages are skipped).

            :param aspects: ProvisioningAspects.

            :returns: A MultiVenueProvisioningPlan.
        """
        # D42 P6: every venue verb sees the engine's run id, with or without
        # a state store, starting with PLAN.
        self._seed_runid(aspects=aspects)
        self.validate(aspects=aspects)

        self._log_stage(stage=PipelineStage.PLAN, event="enter")
        per_venue: Dict[str, ProvisioningPlan] = {}
        for venue_name, provisioner in self._registry.items():
            per_venue[venue_name] = provisioner.plan(aspects=aspects)

        self._plan = PipelinePlan(per_venue_plans=per_venue,
                                  topological_order=self._topo_order)
        self._log_stage(stage=PipelineStage.PLAN, event="exit")

        rtnval = self._plan
        return rtnval

    def apply(self, *,
              aspects: ProvisioningAspects) -> Dict[str, ProvisioningResult]:
        """
            Run the full pipeline.

            Honours ``aspects.dry_run`` by stopping after PLAN.

            :param aspects: ProvisioningAspects.

            :returns: Per-venue ProvisioningResult map.
        """
        self._seed_runid(aspects=aspects)

        # Populate self._plan; the returned plan is consumed via self._plan.
        self.plan(aspects=aspects)

        if aspects.dry_run is True:
            rtnval: Dict[str, ProvisioningResult] = {}
            return rtnval

        if self._state_store is not None:
            self._state_store.create_run(
                runid=self._runid, venues=self._registry.names(),
                lock_timeout_seconds=aspects.lock_timeout_seconds,
            )
            # A re-apply of a saved run: rebuild what its VPN joins created
            # (D80) before this apply overwrites result.yaml.
            self._restore_vpn_joins_from_state(aspects=aspects)

        # D42 P3 / MYT-399: whatever happens in the stages, the state reached
        # so far is persisted and the run is marked APPLIED or FAILED.  No
        # handler: the original exception (including ConfigurationError /
        # SemanticError) propagates unchanged out of the ``finally``.
        succeeded = False
        try:
            # Secrets resolved at LOAD_VALIDATE are bound for every apply
            # stage so venue renderers can read them without any plumbing.
            secrets = self._resolve_bootstrap_secrets()
            with bind_bootstrap_secrets(secrets):
                self._venue_apply_cache = {}
                self._stage_apply_networking(aspects=aspects)
                self._stage_apply_compute(aspects=aspects)
                self._stage_apply_dns_storage_lb(aspects=aspects)
                self._venue_apply_cache = {}
                self._raise_on_venue_errors()
                self._stage_bootstrap_vpn(aspects=aspects)
                self._stage_verify(aspects=aspects)
                self._stage_emit_landscape_inventory(aspects=aspects)
            succeeded = True
        finally:
            if self._state_store is not None:
                if not succeeded:
                    self._record_vpn_join_resources(aspects=aspects)
                self._persist_state()
                status = RunStatus.APPLIED if succeeded else RunStatus.FAILED
                self._state_store.mark_finished(
                    runid=self._runid, status=status,
                    lock_timeout_seconds=aspects.lock_timeout_seconds,
                )

        rtnval = self._results
        return rtnval

    def take_generated_secrets(self) -> Dict[str, str]:
        """
            Hand the operator the secrets venues generated during apply (for
            example Windows admin passwords, MYT-010) and forget them.  They
            are never written to the state store.

            :returns: Map of ``<venue>/<instance>/<purpose>`` to secret
                      (empty when nothing was generated or already taken).
        """
        if self._bootstrap_secrets is None:
            rtnval: Dict[str, str] = {}
            return rtnval
        rtnval = self._bootstrap_secrets.take_generated_secrets()
        return rtnval

    def destroy(self, *, aspects: ProvisioningAspects) -> None:
        """
            Tear down every venue in reverse registration order.

            Requires ``aspects.confirm = True``.  When ``aspects.runid`` is
            not set it is seeded with the engine's run id (a state store
            requires it to be set explicitly).  Every venue is attempted;
            failures are raised together afterwards and the run is then not
            marked destroyed.

            :param aspects: ProvisioningAspects.
            :raises: SchemaSemanticError, ProvisioningDestroyError
        """
        if aspects.confirm is not True:
            raise SchemaSemanticError(
                "ProvisioningEngine.destroy requires aspects.confirm=True."
            )

        if aspects.runid is None and self._state_store is not None:
            raise SchemaSemanticError(
                "ProvisioningEngine.destroy requires aspects.runid when "
                "a state store is configured."
            )

        self._seed_runid(aspects=aspects)

        # A destroy in a fresh process: rebuild what the run's VPN joins
        # created (Twingate connectors, run-created Remote Networks) from the
        # saved apply result, so they are deleted too (D80).
        self._restore_vpn_joins_from_state(aspects=aspects)

        # D42 P3: every venue is swept even when an earlier one fails; the
        # failures are raised together and the run is NOT marked destroyed.
        sweep = DestroySweep(venue_name="<engine>")
        for venue_name, provisioner in reversed(self._registry.items()):
            sweep.run(step="venue {}".format(venue_name),
                      func=lambda p=provisioner: p.destroy(aspects=aspects))
        sweep.raise_if_failed()

        if self._state_store is not None and aspects.runid is not None:
            self._state_store.mark_destroyed(
                runid=aspects.runid,
                lock_timeout_seconds=aspects.lock_timeout_seconds,
            )

        return

    def inventory(self, *, aspects: ProvisioningAspects
                  ) -> Dict[str, List[ProvisionedResource]]:
        """
            Collect inventories from every venue.

            :param aspects: ProvisioningAspects.

            :returns: Per-venue inventory map.
        """
        self._seed_runid(aspects=aspects)
        rtnval: Dict[str, List[ProvisionedResource]] = {}
        for venue_name, provisioner in self._registry.items():
            rtnval[venue_name] = provisioner.inventory(aspects=aspects)
        self._inventory = rtnval
        return rtnval

    # ------------------------------------------------------------------
    # Stage bodies
    # ------------------------------------------------------------------

    _NETWORKING_KINDS = ("network", "subnet", "sg", "security_group",
                         "keypair")
    _COMPUTE_KINDS = ("instance", "volume", "volume_attachment",
                      "shared_filesystem")
    _DNS_STORAGE_LB_KINDS = ("dns", "dns_record", "bucket", "lb",
                             "load_balancer")

    def _stage_apply_networking(self, *,
                                aspects: ProvisioningAspects) -> None:
        """
            APPLY_NETWORKING stage.

            :param aspects: ProvisioningAspects.
        """
        self._log_stage(stage=PipelineStage.APPLY_NETWORKING, event="enter")
        for venue_name, provisioner in self._registry.items():
            result = self._apply_venue_stage(
                venue_name=venue_name, provisioner=provisioner,
                stage="networking", aspects=aspects,
            )
            self._merge_result(venue=venue_name, partial=result)
        self._log_stage(stage=PipelineStage.APPLY_NETWORKING, event="exit")
        return

    def _stage_apply_compute(self, *,
                             aspects: ProvisioningAspects) -> None:
        """
            APPLY_COMPUTE stage.

            :param aspects: ProvisioningAspects.
        """
        self._log_stage(stage=PipelineStage.APPLY_COMPUTE, event="enter")
        for venue_name, provisioner in self._registry.items():
            result = self._apply_venue_stage(
                venue_name=venue_name, provisioner=provisioner,
                stage="compute", aspects=aspects,
            )
            result = self._handle_apply_preemptions(
                venue_name=venue_name, provisioner=provisioner,
                result=result, aspects=aspects,
            )
            self._merge_result(venue=venue_name, partial=result)
        self._log_stage(stage=PipelineStage.APPLY_COMPUTE, event="exit")
        return

    def _stage_apply_dns_storage_lb(self, *,
                                    aspects: ProvisioningAspects) -> None:
        """
            APPLY_DNS_AND_STORAGE_AND_LB stage.

            :param aspects: ProvisioningAspects.
        """
        self._log_stage(
            stage=PipelineStage.APPLY_DNS_AND_STORAGE_AND_LB,
            event="enter",
        )
        for venue_name, provisioner in self._registry.items():
            result = self._apply_venue_stage(
                venue_name=venue_name, provisioner=provisioner,
                stage="dns_storage_lb", aspects=aspects,
            )
            self._merge_result(venue=venue_name, partial=result)
        self._log_stage(
            stage=PipelineStage.APPLY_DNS_AND_STORAGE_AND_LB,
            event="exit",
        )
        return

    def _stage_bootstrap_vpn(self, *,
                             aspects: ProvisioningAspects) -> None:
        """
            BOOTSTRAP_VPN stage — cloud-init was injected at instance create
            time; this stage exists for verify-only re-checks.

            :param aspects: ProvisioningAspects.
        """
        self._log_stage(stage=PipelineStage.BOOTSTRAP_VPN, event="enter")
        # Venues inject cloud-init at create time via the cloudinit renderer.
        # What their VPN joins created in a control plane (Twingate
        # connectors, D80) is recorded here in the venue's apply result, so
        # the persisted state names it.
        for venue_name, provisioner in self._registry.items():
            reconcile = getattr(provisioner, "reconcile_vpn_joins", None)
            if reconcile is None or not callable(reconcile):
                continue
            for step, error in reconcile(aspects=aspects):
                # The record stays in the result; destroy retries it.
                logger.warning("venue=%s: could not remove a VPN join object "
                                "no longer in the spec: %s: %s: %s", venue_name,
                                step, type(error).__name__, error)
        self._record_vpn_join_resources(aspects=aspects)
        self._log_stage(stage=PipelineStage.BOOTSTRAP_VPN, event="exit")
        return

    def _restore_vpn_joins_from_state(self, *,
                                      aspects: ProvisioningAspects) -> None:
        """
            Hand each venue the ``vpn_connector`` / ``vpn_remote_network``
            entries the run's saved ``result.yaml`` holds (D80).  Nothing
            happens without a state store or a saved result.

            :param aspects: ProvisioningAspects (``runid`` set).
        """
        if self._state_store is None or aspects.runid is None:
            return
        result_path = self._state_store.run_dir(runid=aspects.runid) / "result.yaml"
        if not result_path.exists():
            return
        state = self._state_store.load_run(runid=aspects.runid)
        saved = state.results or {}
        for venue_name, provisioner in self._registry.items():
            restore = getattr(provisioner, "restore_vpn_join_resources", None)
            if restore is None or not callable(restore):
                continue
            venue_result = saved.get(venue_name, None)
            if isinstance(venue_result, dict):
                created = venue_result.get("created", None)
            else:
                created = getattr(venue_result, "created", None)
            if created is None or len(created) == 0:
                continue
            restore(entries=list(created), aspects=aspects)
        return

    def _record_vpn_join_resources(self, *,
                                   aspects: ProvisioningAspects) -> None:
        """
            Add what the venues' VPN joins created in a control plane
            (Twingate connectors and run-created Remote Networks, D80) to the
            venue results, once each.  Also called when apply fails, so the
            persisted state names connectors created before the failure.
            It reads the in-memory join ledger only (no control-plane call),
            so it cannot mask the apply's own exception.

            :param aspects: ProvisioningAspects.
        """
        for venue_name, provisioner in self._registry.items():
            collect = getattr(provisioner, "vpn_join_resources", None)
            if collect is None or not callable(collect):
                continue
            prior = self._results.get(venue_name, None)
            known = set()
            if prior is not None:
                known = {(r.kind, r.venue_id) for r in prior.created}
            entries = [entry for entry in collect(aspects=aspects)
                       if (entry.kind, entry.venue_id) not in known]
            if len(entries) > 0:
                self._merge_result(venue=venue_name,
                                   partial=ProvisioningResult(created=entries))
        return

    def _stage_verify(self, *, aspects: ProvisioningAspects) -> None:
        """
            VERIFY stage — collect inventory and check that every created
            instance is present.

            :param aspects: ProvisioningAspects.
            :raises: ProvisioningVerifyError
        """
        self._log_stage(stage=PipelineStage.VERIFY, event="enter")
        self.inventory(aspects=aspects)

        missing: List[str] = []
        for venue_name, result in self._results.items():
            provisioner = self._registry.get(name=venue_name)
            inv = {r.name for r in self._inventory.get(venue_name, [])}
            # MYT-075: only kinds the venue's inventory enumerates can be
            # checked; a DNS upsert or a shared-filesystem attach is never
            # listed by inventory and is not "missing".
            verifiable = provisioner.inventory_kinds()
            for created in result.created:
                if created.name in inv:
                    continue
                # Control-plane objects (Twingate connectors) are not venue
                # resources; no venue inventory lists them.
                if created.kind in CONTROL_PLANE_RESOURCE_KINDS:
                    continue
                if verifiable is not None and created.kind not in verifiable:
                    continue
                if created.kind != "instance":
                    missing.append("{}/{}".format(venue_name, created.name))
                    continue
                # An instance present in `created` but absent from a fresh
                # inventory was terminated mid-poll: a venue-signalled
                # preemption.  Dispatch the policy handler; a FAIL policy
                # re-raises here, REACQUIRE / BEST_EFFORT recover quietly.
                replacement = self._dispatch_preemption(
                    venue_name=venue_name, provisioner=provisioner,
                    instance_name=created.name, venue_id=created.venue_id,
                    stage="verify", aspects=aspects,
                    reason="instance terminated mid-poll during VERIFY",
                )
                if replacement is None:
                    # BEST_EFFORT dropped the instance; it is no longer
                    # expected in inventory and is not a verify failure.
                    continue
                # REACQUIRE produced a replacement; record it and accept it.
                self._absorb_replacement(venue_name=venue_name,
                                         original_name=created.name,
                                         replacement=replacement)

        if len(missing) > 0:
            err_msg_lines = ["VERIFY found instances missing from inventory."]
            err_msg_lines.append("MISSING:")
            for entry in missing:
                err_msg_lines.append("    {}".format(entry))
            err_msg = os.linesep.join(err_msg_lines)
            raise ProvisioningVerifyError(err_msg)

        self._log_stage(stage=PipelineStage.VERIFY, event="exit")
        return

    def _stage_emit_landscape_inventory(self, *,
                                        aspects: ProvisioningAspects
                                        ) -> None:
        """
            EMIT_LANDSCAPE_INVENTORY stage.

            :param aspects: ProvisioningAspects.
        """
        self._log_stage(
            stage=PipelineStage.EMIT_LANDSCAPE_INVENTORY,
            event="enter",
        )
        emitter = LandscapeEmitter(spec=self._spec,
                                   inventory=self._inventory,
                                   control_planes=self._control_planes)
        self._landscape = emitter.emit(aspects=aspects)

        if self._state_store is not None:
            self._state_store.write_landscape(runid=self._runid,
                                              landscape=self._landscape)

        self._log_stage(
            stage=PipelineStage.EMIT_LANDSCAPE_INVENTORY,
            event="exit",
        )
        return

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _overrides_apply_subset(provisioner: CloudProvisioner) -> bool:
        """
            Whether a venue implements its own kind-scoped ``apply_subset``.

            :param provisioner: The venue provisioner.

            :returns: True when ``apply_subset`` is overridden.
        """
        impl = getattr(type(provisioner), "apply_subset", None)
        rtnval = impl is not CloudProvisioner.apply_subset
        return rtnval

    def _apply_venue_stage(self, *, venue_name: str,
                           provisioner: CloudProvisioner, stage: str,
                           aspects: ProvisioningAspects) -> ProvisioningResult:
        """
            Return one apply stage's share of a venue's apply result.

            A venue with a real kind-scoped ``apply_subset`` is asked per
            stage.  Every other venue's ``apply()`` runs exactly once per
            engine apply (the base ``apply_subset`` re-ran the whole apply for
            each stage and its filter dropped the instances, volumes and
            buckets created by the first run, MYT-074); its result is split
            by kind: networking kinds, compute kinds (with the venue's skipped
            names and errors, so preemption errors reach the compute-stage
            handler once), and every remaining kind in the last stage so no
            kind is dropped.

            :param venue_name: Venue name.
            :param provisioner: The venue provisioner.
            :param stage: "networking", "compute" or "dns_storage_lb".
            :param aspects: ProvisioningAspects.

            :returns: The stage's ProvisioningResult.
        """
        stage_kinds = {
            "networking": self._NETWORKING_KINDS,
            "compute": self._COMPUTE_KINDS,
            "dns_storage_lb": self._DNS_STORAGE_LB_KINDS,
        }
        if self._overrides_apply_subset(provisioner):
            rtnval = provisioner.apply_subset(kinds=list(stage_kinds[stage]),
                                              aspects=aspects)
            return rtnval

        full = self._venue_apply_cache.get(venue_name, None)
        if full is None:
            full = provisioner.apply(aspects=aspects)
            self._venue_apply_cache[venue_name] = full

        early = set(self._NETWORKING_KINDS) | set(self._COMPUTE_KINDS)

        def _wanted(kind: str) -> bool:
            if stage == "dns_storage_lb":
                rtnval = kind not in early
                return rtnval
            rtnval = kind in stage_kinds[stage]
            return rtnval

        created = [r for r in full.created if _wanted(r.kind)]
        updated = [r for r in full.updated if _wanted(r.kind)]
        skipped: List[Any] = []
        errors: List[Any] = []
        if stage == "compute":
            skipped = list(full.skipped)
            errors = list(full.errors)
        rtnval = ProvisioningResult(created=created, updated=updated,
                                    skipped=skipped, errors=errors)
        return rtnval

    def _raise_on_venue_errors(self) -> None:
        """
            Fail the run when a venue reported apply errors (MYT-400).

            Preemption errors were consumed by the compute stage; anything
            left is a resource that was not created.

            :raises: ProvisioningApplyError
        """
        failed: Dict[str, List[Any]] = {}
        for venue_name, result in self._results.items():
            if len(result.errors) > 0:
                failed[venue_name] = list(result.errors)
        if len(failed) == 0:
            return
        err_msg_lines = ["Apply finished with venue errors; the run is "
                         "marked failed."]
        for venue_name, errors in failed.items():
            for entry in errors:
                if isinstance(entry, dict):
                    text = "{}: {}".format(entry.get("resource", "?"),
                                           entry.get("error", entry))
                else:
                    text = str(entry)
                err_msg_lines.append("    {}/{}".format(venue_name, text))
        err_msg = os.linesep.join(err_msg_lines)
        raise ProvisioningApplyError(err_msg, errors=failed)

    def _merge_result(self, *, venue: str,
                      partial: ProvisioningResult) -> None:
        """
            Merge a stage's per-venue partial result into the running map.

            :param venue: Venue name.
            :param partial: Stage partial result.
        """
        prior = self._results.get(venue, None)
        if prior is None:
            self._results[venue] = ProvisioningResult(
                created=list(partial.created),
                updated=list(partial.updated),
                skipped=list(partial.skipped),
                errors=list(partial.errors),
            )
            return

        merged_created = list(prior.created) + list(partial.created)
        merged_updated = list(prior.updated) + list(partial.updated)
        merged_skipped = list(prior.skipped) + list(partial.skipped)
        merged_errors = list(prior.errors) + list(partial.errors)
        self._results[venue] = ProvisioningResult(
            created=merged_created, updated=merged_updated,
            skipped=merged_skipped, errors=merged_errors,
        )
        return

    # ------------------------------------------------------------------
    # Preemption integration
    # ------------------------------------------------------------------

    def _instance_spec_for(self, *, name: str) -> Optional[CloudInstance]:
        """
            Build the CloudInstance spec for a named instance, if declared.

            The engine spec is a normalised dict; the preemption handler needs
            a typed CloudInstance (it reads ``vpn_join`` and the policy).

            :param name: Logical instance name.

            :returns: A CloudInstance, or None when the name is not declared
                      as an instance in the spec.
        """
        for entry in self._spec.get("instances", []):
            if isinstance(entry, CloudInstance):
                if entry.name != name:
                    continue
                rtnval: Optional[CloudInstance] = entry
                return rtnval
            if not isinstance(entry, dict) or entry.get("name", None) != name:
                continue
            try:
                rtnval = CloudInstance.from_dict(entry)
            except SchemaValidationError:
                # A spec entry too thin to promote (no image / size) cannot
                # drive a typed preemption decision; fall back to None so the
                # caller treats it as a plain verify miss. A SchemaSemanticError
                # is intentionally NOT caught -- it must bubble.
                rtnval = None
            return rtnval
        rtnval = None
        return rtnval

    def _dispatch_preemption(self, *, venue_name: str,
                             provisioner: CloudProvisioner,
                             instance_name: str, venue_id: str,
                             stage: str, aspects: ProvisioningAspects,
                             reason: str
                             ) -> Optional[ProvisionedResource]:
        """
            Build a PreemptionEvent and dispatch it to ``handle_preemption``.

            The instance's ``preemption_policy`` drives the branch: FAIL
            re-raises (ProvisioningPreemptionError bubbles), REACQUIRE returns
            a replacement ProvisionedResource, BEST_EFFORT returns None.

            :param venue_name: Venue the preemption was observed on.
            :param provisioner: The venue provisioner.
            :param instance_name: Logical name of the preempted instance.
            :param venue_id: Venue-side id that was reclaimed (may be empty
                             when the venue lost track of it).
            :param stage: "apply" or "verify".
            :param aspects: ProvisioningAspects.
            :param reason: Human-readable preemption reason.

            :returns: A replacement ProvisionedResource on REACQUIRE; None on
                      BEST_EFFORT.
            :raises: ProvisioningPreemptionError
        """
        spec_instance = self._instance_spec_for(name=instance_name)
        if spec_instance is None:
            err_msg_lines = [
                "VERIFY found an instance missing from inventory."
            ]
            err_msg_lines.append("MISSING:")
            err_msg_lines.append("    {}/{}".format(venue_name,
                                                    instance_name))
            err_msg = os.linesep.join(err_msg_lines)
            raise ProvisioningVerifyError(err_msg)

        effective_venue_id = venue_id if venue_id is not None and len(
            venue_id) > 0 else "unknown"

        logger.warning(
            "runid=%s venue=%s stage=%s detected preemption of instance=%s "
            "(policy=%s); dispatching handler.",
            self._runid, venue_name, stage, instance_name,
            spec_instance.preemption_policy,
        )

        replacement = handle_preemption(
            spec=spec_instance,
            policy=spec_instance.preemption_policy,
            provisioner=provisioner, stage=stage, aspects=aspects,
            venue_id=effective_venue_id, reason=reason,
        )
        rtnval = replacement
        return rtnval

    def _absorb_replacement(self, *, venue_name: str, original_name: str,
                            replacement: ProvisionedResource) -> None:
        """
            Record a REACQUIRE replacement into the running results/inventory.

            The replacement carries the same logical name but a new venue id;
            it supersedes the original entry so VERIFY and EMIT see the live
            resource.

            :param venue_name: Venue the replacement belongs to.
            :param original_name: Logical name of the superseded instance.
            :param replacement: The replacement ProvisionedResource.
        """
        prior = self._results.get(venue_name, None)
        if prior is not None:
            new_created = [
                r for r in prior.created if r.name != original_name
            ]
            new_created.append(replacement)
            self._results[venue_name] = ProvisioningResult(
                created=new_created,
                updated=list(prior.updated),
                skipped=list(prior.skipped),
                errors=list(prior.errors),
            )

        venue_inv = self._inventory.get(venue_name, None)
        if venue_inv is None:
            self._inventory[venue_name] = [replacement]
            return
        refreshed = [r for r in venue_inv if r.name != original_name]
        refreshed.append(replacement)
        self._inventory[venue_name] = refreshed
        return

    def _handle_apply_preemptions(self, *, venue_name: str,
                                  provisioner: CloudProvisioner,
                                  result: ProvisioningResult,
                                  aspects: ProvisioningAspects
                                  ) -> ProvisioningResult:
        """
            Inspect an apply-stage result for venue-signalled preemptions.

            A venue signals a preemption noticed during apply's match-then-act
            with an error entry whose ``kind`` is ``"preemption"`` (carrying
            the reclaimed ``resource`` name and, when known, its ``venue_id``).
            Each is dispatched to ``handle_preemption``; a FAIL policy
            re-raises, REACQUIRE swaps in the replacement, BEST_EFFORT drops
            the entry.

            :param venue_name: Venue the result came from.
            :param provisioner: The venue provisioner.
            :param result: The apply-stage ProvisioningResult.
            :param aspects: ProvisioningAspects.

            :returns: The result with any REACQUIRE / BEST_EFFORT fix-ups
                      applied.
            :raises: ProvisioningPreemptionError
        """
        preempted: List[Dict[str, str]] = []

        for err in result.errors:
            if not isinstance(err, dict):
                continue
            if err.get("kind", None) != "preemption":
                continue
            preempted.append({
                "name": err.get("resource", ""),
                "venue_id": err.get("venue_id", ""),
            })

        if len(preempted) == 0:
            rtnval = result
            return rtnval

        created = list(result.created)
        for entry in preempted:
            inst_name = entry["name"]
            replacement = self._dispatch_preemption(
                venue_name=venue_name, provisioner=provisioner,
                instance_name=inst_name, venue_id=entry["venue_id"],
                stage="apply", aspects=aspects,
                reason="venue reported instance preempted during APPLY",
            )
            created = [r for r in created if r.name != inst_name]
            if replacement is not None:
                created.append(replacement)

        kept_errors = [
            e for e in result.errors
            if not (isinstance(e, dict)
                    and e.get("kind", None) == "preemption")
        ]
        rtnval = ProvisioningResult(
            created=created, updated=list(result.updated),
            skipped=list(result.skipped), errors=kept_errors,
        )
        return rtnval

    def _seed_runid(self, *, aspects: ProvisioningAspects) -> None:
        """
            Seed ``aspects.runid`` with the engine's run id when unset
            (D42 P6), so every venue verb sees the run id whether or not a
            state store is configured.  A run id the caller set is kept.

            :param aspects: ProvisioningAspects.
        """
        if aspects.runid is None:
            aspects.runid = self._runid
        return

    def _log_stage(self, *, stage: PipelineStage, event: str) -> None:
        """
            Log a stage entry/exit transition.

            :param stage: The PipelineStage.
            :param event: "enter" or "exit".
        """
        ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        line = "{} runid={} stage={} event={}".format(
            ts, self._runid, stage.value, event,
        )
        logger.info(line)
        if self._state_store is not None:
            try:
                self._state_store.append_log(runid=self._runid, line=line)
            except OSError:
                # A filesystem error appending the stage log must never break
                # the pipeline; we already log via the module logger.
                logger.warning("Failed to append stage log line.")
        return

    def _persist_state(self) -> None:
        """
            Write the current state to the store.
        """
        if self._state_store is None:
            return
        plan_dict: Dict[str, Any] = {}
        if self._plan is not None:
            plan_dict = self._plan.to_dict()

        state = RunState(
            runid=self._runid,
            spec=self._spec,
            plan=plan_dict,
            results=self._results,
            inventory=self._inventory,
        )
        self._state_store.write_state(runid=self._runid, state=state)
        return
