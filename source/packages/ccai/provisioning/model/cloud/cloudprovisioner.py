"""
    .. module:: cloudprovisioner
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Abstract base class for cloud venue provisioners.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging
import os

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.plannedaction import PlannedAction
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.cloud.provisioningresult import (
    ProvisioningResult
)
from ccai.provisioning.model.cloud.validationresult import ValidationResult
from ccai.provisioning.model.vpn.twingatejoin import (
    destroy_twingate_joins, is_twingate_join, reconcile_twingate_joins,
    restore_twingate_ledger, twingate_join_resources, twingate_ledger
)
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)


_logger = logging.getLogger(__name__)


# Dependency-order weights for kinds.  Lower numbers run first (apply); the
# engine reverses this for destroy.  Subclasses do not implement ordering;
# the base class provides _destroy_order(plan).
_KIND_ORDER: Dict[str, int] = {
    "network": 10,
    "subnet": 20,
    "sg": 30,
    "security_group": 30,
    "keypair": 40,
    "image": 50,
    "instance": 60,
    "volume": 70,
    "volume_attachment": 80,
    "shared_filesystem": 90,
    "bucket": 100,
    "lb": 110,
    "load_balancer": 110,
    "dns": 120,
    "dns_record": 120,
}


class CloudProvisioner(ABC):
    """
        Abstract base for cloud-venue provisioners.

        Defines the five-verb lifecycle every venue plugin implements:

            validate  — shape + semantic checks; no remote I/O.
            plan      — dry-run; reads venue, returns ProvisioningPlan.
            apply     — match-then-act; idempotent.
            destroy   — reverse-order teardown; gated by aspects.confirm.
            inventory — enumerate owned resources.

        Two contracts every subclass must honour:

        * Idempotence — `apply ∘ apply = apply`.  Subclasses achieve this with
          read-before-create on every resource: look up by owner tag,
          compare shape, create only when absent.
        * Inversibility — `destroy ∘ apply = nop` (modulo external state).
          Required so CI runs can clean up after themselves.

        Both contracts are proven by property tests against the in-memory
        FakeCloudProvisioner reference subclass.

        Required template for every resource kind:

            def _ensure_<kind>(self, *, desired, aspects):
                existing = self._read_<kind>_by_tag(desired=desired, aspects=aspects)
                if existing is None:
                    created = self._create_<kind>(desired=desired, aspects=aspects)
                    rtnval = created
                elif not self._<kind>_matches(existing=existing, desired=desired):
                    updated = self._update_<kind>(existing=existing,
                                                  desired=desired,
                                                  aspects=aspects)
                    rtnval = updated
                else:
                    rtnval = existing
                return rtnval

        Every created resource carries the ownership tag pair
        (OWNER_TAG_KEY, OWNER_TAG_VALUE) so subsequent reads (and destroys)
        can identify codecraftai-owned resources without false positives.
    """

    OWNER_TAG_KEY: str = "ccai:owned-by"
    OWNER_TAG_VALUE: str = "codecraftai-provisioning"

    def __init__(self, *, venue: CloudVenue,
                 spec: Optional[Any] = None) -> None:
        """
            Initialise the cloud provisioner.

            :param venue: The CloudVenue this provisioner targets.
            :param spec: Optional venue-scoped spec object.  May be None when
                         a subclass is being used purely for inventory or
                         destroy from a persisted runid.
        """
        self._venue: CloudVenue = venue
        self._spec: Optional[Any] = spec
        return

    @property
    def venue(self) -> CloudVenue:
        """
            Return the CloudVenue this provisioner is bound to.

            :returns: The CloudVenue.
        """
        rtnval = self._venue
        return rtnval

    @property
    def spec(self) -> Optional[Any]:
        """
            Return the venue-scoped spec, if any.

            :returns: The spec object or None.
        """
        rtnval = self._spec
        return rtnval

    @abstractmethod
    def validate(self, *, aspects: Any) -> ValidationResult:
        """
            Validate the venue-scoped spec.

            No remote I/O is performed.  Failures raise SchemaSemanticError
            with a multi-line message enumerating every offending resource.

            :param aspects: Aspects controlling validation behaviour.

            :returns: A ValidationResult with ok=True on success.
            :raises: SchemaSemanticError
        """
        raise NotImplementedError(
            "{}.validate must be implemented by subclasses.".format(
                type(self).__name__
            )
        )

    @abstractmethod
    def plan(self, *, aspects: Any) -> ProvisioningPlan:
        """
            Compute a dry-run plan of intended actions.

            Reads venue state but performs no mutation.

            :param aspects: Aspects controlling planning behaviour.

            :returns: A ProvisioningPlan.
        """
        raise NotImplementedError(
            "{}.plan must be implemented by subclasses.".format(
                type(self).__name__
            )
        )

    @abstractmethod
    def apply(self, *, aspects: Any) -> ProvisioningResult:
        """
            Apply the plan in match-then-act fashion.

            Idempotent: running apply twice in succession yields the same
            inventory.

            :param aspects: Aspects controlling apply behaviour.

            :returns: A ProvisioningResult.
        """
        raise NotImplementedError(
            "{}.apply must be implemented by subclasses.".format(
                type(self).__name__
            )
        )

    def destroy(self, *, aspects: Any) -> None:
        """
            Tear down every owned resource in reverse dependency order.

            Gated by ``aspects.confirm = True``.  Without confirmation, this
            method raises SemanticError before dispatching to subclass code.

            :param aspects: Aspects controlling destroy behaviour.

            :raises: SchemaSemanticError
        """
        confirm = self._aspect_attr(aspects=aspects, name="confirm",
                                    default=False)
        if confirm is not True:
            err_msg = (
                "CloudProvisioner.destroy requires aspects.confirm=True "
                "to prevent accidental destruction."
            )
            raise SchemaSemanticError(err_msg)

        # The venue teardown first (the hosts go away), then the Twingate
        # connectors of the run (D80).  The connector cleanup runs whatever
        # the venue teardown raised: a ProvisioningDestroyError is merged
        # with the cleanup failures below; any other error (including
        # ConfigurationError / SemanticError, which are never caught here)
        # propagates unchanged once the cleanup has been attempted.
        venue_error: Optional[ProvisioningDestroyError] = None
        venue_done = False
        try:
            try:
                self._destroy_impl(aspects=aspects)
            except ProvisioningDestroyError as xcpt:
                venue_error = xcpt
            venue_done = True
        finally:
            if not venue_done:
                left = self._destroy_vpn_connectors(aspects=aspects)
                for step, error in left:
                    _logger.warning("Twingate cleanup after a failed venue "
                                    "destroy left %s: %s: %s", step,
                                    type(error).__name__, error)

        vpn_failures = self._destroy_vpn_connectors(aspects=aspects)
        if venue_error is not None and len(vpn_failures) == 0:
            raise venue_error
        if len(vpn_failures) > 0:
            failures = list(vpn_failures)
            if venue_error is not None:
                failures = list(venue_error.failures) + failures
            err_msg_lines = ["Destroy left resources behind; every step was "
                             "attempted."]
            err_msg_lines.append("VENUE: {}".format(self._venue.name))
            err_msg_lines.append("FAILURES:")
            for step, error in failures:
                err_msg_lines.append("    {}: {}: {}".format(
                    step, type(error).__name__, error))
            err_msg = os.linesep.join(err_msg_lines)
            raise ProvisioningDestroyError(err_msg, failures=failures)
        return

    def vpn_join_resources(self, *, aspects: Any) -> List[ProvisionedResource]:
        """
            The control-plane objects this run's apply created for its VPN
            joins (Twingate connectors, and Remote Networks the run created),
            as apply-result entries (D80).  The engine adds them to the venue's
            apply result; they carry ids, never secrets.

            :param aspects: Aspects carrying the run id.

            :returns: The entries (empty without a Twingate join).
        """
        rtnval: List[ProvisionedResource] = []
        control_plane = getattr(self, "_vpn_control_plane", None)
        run_id = self._aspect_attr(aspects=aspects, name="runid", default=None)
        if control_plane is None or run_id is None:
            return rtnval
        rtnval = twingate_join_resources(vpn_control_plane=control_plane,
                                         run_id=str(run_id))
        return rtnval

    def restore_vpn_join_resources(self, *, entries: List[Any],
                                   aspects: Any) -> int:
        """
            Rebuild the run's Twingate record from saved apply-result entries
            (``vpn_connector`` / ``vpn_remote_network`` in ``result.yaml``),
            so a destroy or re-apply in a fresh process deletes the right
            connectors and the Remote Networks the run created (D80).

            :param entries: The venue's saved ``created`` entries (dicts or
                            ProvisionedResource); other kinds are ignored.
            :param aspects: Aspects carrying the run id.

            :returns: The number of records restored.
        """
        rtnval = 0
        control_plane = getattr(self, "_vpn_control_plane", None)
        run_id = self._aspect_attr(aspects=aspects, name="runid", default=None)
        if control_plane is None or run_id is None or len(str(run_id)) == 0:
            return rtnval
        rtnval = restore_twingate_ledger(vpn_control_plane=control_plane,
                                         run_id=str(run_id), entries=entries)
        return rtnval

    def reconcile_vpn_joins(self, *, aspects: Any) -> List[Tuple[str, BaseException]]:
        """
            After a re-apply: delete this run's Twingate connectors whose
            instance left the spec (and Remote Networks the run created that
            nothing uses any more, once empty).  Failures are returned, the
            records stay and a later destroy retries them.

            :param aspects: Aspects carrying the run id.

            :returns: The ``(step, exception)`` failures.
        """
        failures: List[Tuple[str, BaseException]] = []
        control_plane = getattr(self, "_vpn_control_plane", None)
        run_id = self._aspect_attr(aspects=aspects, name="runid", default=None)
        if control_plane is None or run_id is None or len(str(run_id)) == 0:
            return failures
        if twingate_ledger(vpn_control_plane=control_plane,
                           run_id=str(run_id)) is None:
            return failures
        # Only a spec whose instances can be read is compared: an unreadable
        # spec must never read as "every instance was removed".
        spec_instances = getattr(self._spec, "instances", None)
        if spec_instances is None:
            return failures
        instances = list(spec_instances)
        sweep = _FailureCollector()
        reconcile_twingate_joins(vpn_control_plane=control_plane,
                                 instances=instances, run_id=str(run_id),
                                 aspects=aspects, sweep=sweep)
        failures = sweep.failures
        return failures

    def _destroy_vpn_connectors(self, *,
                                aspects: Any) -> List[Tuple[str, BaseException]]:
        """
            Delete the run's Twingate connectors (and the Remote Networks the
            run created, once empty) through the venue's
            ``_vpn_control_plane``, attempting every step.

            :param aspects: Aspects carrying the run id.

            :returns: The ``(step, exception)`` failures.
        """
        failures: List[Tuple[str, BaseException]] = []
        control_plane = getattr(self, "_vpn_control_plane", None)
        run_id = self._aspect_attr(aspects=aspects, name="runid", default=None)
        if control_plane is None or run_id is None or len(str(run_id)) == 0:
            return failures

        instances = list(getattr(self._spec, "instances", None) or [])
        has_join = any(is_twingate_join(instance=inst) for inst in instances)
        ledger = twingate_ledger(vpn_control_plane=control_plane,
                                 run_id=str(run_id))
        if not has_join and ledger is None:
            return failures

        sweep = _FailureCollector()
        destroy_twingate_joins(vpn_control_plane=control_plane,
                               instances=instances, run_id=str(run_id),
                               aspects=aspects, sweep=sweep)
        failures = sweep.failures
        return failures

    @abstractmethod
    def _destroy_impl(self, *, aspects: Any) -> None:
        """
            Subclass hook for destroy after confirm-gating.

            :param aspects: Aspects.
        """
        raise NotImplementedError(
            "{}._destroy_impl must be implemented by subclasses.".format(
                type(self).__name__
            )
        )

    @abstractmethod
    def inventory(self, *, aspects: Any) -> List[ProvisionedResource]:
        """
            Return an inventory of currently-known owned resources.

            :param aspects: Aspects controlling inventory behaviour.

            :returns: A list of ProvisionedResource entries.
        """
        raise NotImplementedError(
            "{}.inventory must be implemented by subclasses.".format(
                type(self).__name__
            )
        )

    def apply_subset(self, *, kinds: List[str],
                     aspects: Any) -> ProvisioningResult:
        """
            Apply only the subset of the spec whose kinds match.

            Default implementation calls ``apply`` and filters the result.
            Subclasses may override for finer-grained control.

            :param kinds: List of resource kind strings to include.
            :param aspects: Aspects controlling apply behaviour.

            :returns: A filtered ProvisioningResult.
        """
        full_result = self.apply(aspects=aspects)

        wanted = set(kinds)
        filtered_created = [r for r in full_result.created if r.kind in wanted]
        filtered_updated = [r for r in full_result.updated if r.kind in wanted]

        rtnval = ProvisioningResult(created=filtered_created,
                                    updated=filtered_updated,
                                    skipped=list(full_result.skipped),
                                    errors=list(full_result.errors))
        return rtnval

    @classmethod
    def inventory_kinds(cls) -> Optional[FrozenSet[str]]:
        """
            The resource kinds this venue's ``inventory()`` enumerates.

            The engine's VERIFY stage only checks created resources of these
            kinds against the inventory; a kind the inventory never lists (a
            DNS upsert, an attach of an existing shared filesystem) cannot be
            verified that way.  ``None`` (the default) means every kind is
            listed.

            :returns: A frozenset of kind strings, or None for "all kinds".
        """
        rtnval: Optional[FrozenSet[str]] = None
        return rtnval

    @classmethod
    def supports_preemption(cls) -> bool:
        """
            Whether this venue offers spot / preemptible / interruptible
            capacity.

            Consulted by the spec validator for documentation purposes only;
            it does not change behaviour — the ``preemption_policy`` field is
            honoured on every venue (on venues that never preempt, all three
            policy values are simply equivalent).

            :returns: True when the venue can reclaim instances; False by
                      default.
        """
        rtnval = False
        return rtnval

    @classmethod
    def _planned_action_for(cls, *, intent: PlannedActionIntent,
                            resource_kind: str, resource_name: str,
                            diff: Optional[Dict[str, Any]] = None
                            ) -> PlannedAction:
        """
            Helper used by plan() implementations to build a PlannedAction.

            :param intent: PlannedActionIntent.
            :param resource_kind: Kind string.
            :param resource_name: Resource name.
            :param diff: Optional diff payload.

            :returns: A PlannedAction.
        """
        rtnval = PlannedAction(intent=intent, resource_kind=resource_kind,
                               resource_name=resource_name, diff=diff)
        return rtnval

    @classmethod
    def _destroy_order(cls, *,
                       plan: ProvisioningPlan) -> List[PlannedAction]:
        """
            Return the actions in reverse dependency order for destroy.

            Uses the static _KIND_ORDER weighting and reverses it; ties are
            broken alphabetically on resource_name (stable, reversed).

            :param plan: The ProvisioningPlan to reverse.

            :returns: A new list of PlannedAction in destroy order.
        """
        def _weight(action: PlannedAction) -> int:
            rtnval = _KIND_ORDER.get(action.resource_kind, 1000)
            return rtnval

        sorted_forward = sorted(
            plan.actions,
            key=lambda a: (_weight(a), a.resource_name),
        )
        rtnval = list(reversed(sorted_forward))
        return rtnval

    @classmethod
    def _read_by_tag_contract(cls) -> Dict[str, str]:
        """
            Contract documentation for subclass `_read_<kind>_by_tag` helpers.

            Subclasses must look up resources by the owner-tag pair, never by
            name alone — venue name collisions are common and the tag pair
            is the only stable ownership signal.

            :returns: Dict {OWNER_TAG_KEY: OWNER_TAG_VALUE}.
        """
        rtnval = {cls.OWNER_TAG_KEY: cls.OWNER_TAG_VALUE}
        return rtnval

    @staticmethod
    def _aspect_attr(*, aspects: Any, name: str, default: Any) -> Any:
        """
            Read a named attribute from an aspects object or dict.

            Tolerates None aspects and dict-shaped aspects so callers can
            pass either an Aspects subclass or a small dict during tests.

            :param aspects: Aspects object or dict.
            :param name: Attribute name.
            :param default: Default if missing.

            :returns: The attribute value or default.
        """
        if aspects is None:
            rtnval = default
            return rtnval
        if isinstance(aspects, dict):
            rtnval = aspects.get(name, default)
            return rtnval
        rtnval = getattr(aspects, name, default)
        return rtnval
class _FailureCollector:
    """
        The DestroySweep step protocol (``run`` / ``attempt``) for the base
        class's VPN cleanup; the base raises the collected failures itself.
    """

    def __init__(self) -> None:
        self.failures: List[Tuple[str, BaseException]] = []
        return

    def run(self, *, step: str, func: Callable[[], Any]) -> Optional[Any]:
        """
            Run one step, recording an ``Exception`` it raises.

            :param step: Step label.
            :param func: The step.

            :returns: The step's value, or None when it failed.
        """
        try:
            rtnval = func()
        # D42 P3: every destroy step is attempted and failures are raised
        # together; ConfigurationError / SemanticError (BaseException) pass.
        except Exception as xcpt:
            _logger.warning("Destroy step failed: %s: %s", step, xcpt)
            self.failures.append((step, xcpt))
            rtnval = None
        return rtnval

    def attempt(self, *, step: str, func: Callable[[], Any]) -> bool:
        """
            Run one step like :meth:`run`; report whether it succeeded.

            :param step: Step label.
            :param func: The step.

            :returns: True when the step raised nothing.
        """
        before = len(self.failures)
        self.run(step=step, func=func)
        rtnval = len(self.failures) == before
        return rtnval


