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
        Reject VPN joins the venue cannot bootstrap (D42 MYT-076/588).

        A Twingate connector is never minted: it needs the Twingate network
        name and a credential reference for its connector tokens (access and
        refresh token) on the join spec.  ``VPNJoinSpec`` does not carry those
        fields yet, so every Twingate join fails validation until it does
        (upstream follow-up).

        :param instances: The CloudInstance objects of the venue spec.
        :param venue_name: Venue (provider) name, for the message.

        :returns: Error records (empty when every join can be honoured).
    """
    rtnval: List[Dict[str, str]] = []
    for instance in instances:
        vpn_join = getattr(instance, "vpn_join", None)
        if vpn_join is None or vpn_join.provider != "twingate":
            continue
        rtnval.append(unsupported_feature_error(
            resource=getattr(instance, "name", "<unnamed>"),
            venue_name=venue_name,
            feature="A Twingate vpn_join",
            hint="Twingate connector tokens are never minted; the join spec "
                 "must name the Twingate network and the credential holding "
                 "the connector tokens, which VPNJoinSpec cannot carry yet.",
        ))
    return rtnval


__all__ = [
    "preemption_policy_errors",
    "supports_reacquire",
    "unsupported_feature_error",
    "vpn_join_errors",
]
