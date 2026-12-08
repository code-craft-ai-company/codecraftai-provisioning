"""
    .. module:: venuevalidation
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared validate-time checks for features a venue cannot
        honour (D42 P4), returning error records venues aggregate into their
        own validate() error report.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    Every function returns a list of ``{"resource": <name>, "error": <text>}``
    records (the shape the venue validators already aggregate) instead of
    raising, so a venue reports all problems in one pass.  Use
    :func:`unsupported_feature_error` to build a record for a venue-specific
    feature (VLAN networks, instance security groups, ...).
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, Iterable, List

from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.model.vpn.twingatejoin import (
    is_twingate_join, twingate_join_error_text, twingate_join_problems,
    twingate_run_problems
)


def unsupported_feature_error(*, resource: str, venue_name: str,
                              feature: str, hint: str = "") -> Dict[str, str]:
    """
        Build one validate() error record for a feature the venue cannot
        honour yet.

        :param resource: Name of the offending resource.
        :param venue_name: Venue (provider) name, for the message.
        :param feature: Short description of the unsupported feature.
        :param hint: Optional remedy appended to the message.

        :returns: An error record ``{"resource": ..., "error": ...}``.
    """
    text = "{} is not supported on venue {}.".format(feature, venue_name)
    if len(hint) > 0:
        text = "{} {}".format(text, hint)
    rtnval = {"resource": resource, "error": text}
    return rtnval


def supports_reacquire(*, provisioner: Any) -> bool:
    """
        Whether a provisioner implements the ``reacquire_instance`` hook the
        REACQUIRE preemption policy needs.

        :param provisioner: A CloudProvisioner.

        :returns: True when ``reacquire_instance`` is callable.
    """
    hook = getattr(provisioner, "reacquire_instance", None)
    rtnval = hook is not None and callable(hook)
    return rtnval


def preemption_policy_errors(*, provisioner: Any, instances: Iterable[Any],
                             venue_name: str) -> List[Dict[str, str]]:
    """
        Reject ``preemption_policy=REACQUIRE`` on a venue that cannot
        reacquire an instance (MYT-398, D42 P4).

        :param provisioner: The venue CloudProvisioner.
        :param instances: The CloudInstance objects of the venue spec.
        :param venue_name: Venue (provider) name, for the message.

        :returns: Error records (empty when every policy can be honoured).
    """
    rtnval: List[Dict[str, str]] = []
    if supports_reacquire(provisioner=provisioner):
        return rtnval
    for instance in instances:
        policy = getattr(instance, "preemption_policy", None)
        if policy is None:
            continue
        value = policy.value if isinstance(policy, PreemptionPolicy) else policy
        if value != PreemptionPolicy.REACQUIRE.value:
            continue
        rtnval.append(unsupported_feature_error(
            resource=getattr(instance, "name", "<unnamed>"),
            venue_name=venue_name,
            feature="preemption_policy=REACQUIRE",
            hint="The venue cannot recreate a reclaimed instance; use FAIL "
                 "or BEST_EFFORT.",
        ))
    return rtnval


def vpn_join_errors(*, instances: Iterable[Any],
                    venue_name: str) -> List[Dict[str, str]]:
    """
        Report the VPN joins the venue cannot bootstrap.

        A Twingate join (D80) is provisioned by the run: the Remote Network
        named by ``vpn_join.network`` is created when missing, a connector
        named from ``vpn_join.hostname_template`` is created in it and its
        tokens are generated for the instance's cloud-init.  This check
        reports, in one record per instance, every join field that makes
        that impossible (see
        :func:`ccai.provisioning.model.vpn.twingatejoin.twingate_join_problems`),
        and one record per connector name two instances would share.

        :param instances: The CloudInstance objects of the venue spec.
        :param venue_name: Venue (provider) name, for the message.

        :returns: Error records (empty when every join can be honoured).
    """
    rtnval: List[Dict[str, str]] = []
    instances = list(instances or [])
    for instance in instances:
        if not is_twingate_join(instance=instance):
            continue
        problems = twingate_join_problems(instance=instance)
        if len(problems) == 0:
            continue
        text = "{} (venue {}).".format(
            twingate_join_error_text(problems=problems).rstrip("."), venue_name)
        rtnval.append({"resource": getattr(instance, "name", "<unnamed>"),
                       "error": text})
    for record in twingate_run_problems(instances=instances):
        rtnval.append({"resource": record["resource"],
                       "error": "{} (venue {}).".format(
                           record["error"].rstrip("."), venue_name)})
    return rtnval


__all__ = [
    "preemption_policy_errors",
    "supports_reacquire",
    "unsupported_feature_error",
    "vpn_join_errors",
]
