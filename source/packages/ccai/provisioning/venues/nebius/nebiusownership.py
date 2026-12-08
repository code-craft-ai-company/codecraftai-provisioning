"""
    .. module:: nebiusownership
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Run-scoped Nebius names, the same-named-foreign-resource check
        and the neutral-to-Nebius security rule translation.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import ipaddress
import os

from typing import Any, Dict, List, Optional, Tuple

from ccai.provisioning.model.cloud.networkprotocol import NetworkProtocol
from ccai.provisioning.venues.nebius.nebiuserrors import (
    NebiusOperationError
)
from ccai.provisioning.venues.nebius.nebiuslabeltranslator import (
    RUN_ID_LABEL_KEY
)
from ccai.provisioning.venues.runscope import (
    raise_foreign_resource_conflict, run_scoped_name
)


# Nebius resource names are limited to 63 characters.
NEBIUS_NAME_MAX = 63

VENUE_NAME = "nebius"


def run_vpc_name(*, network_name: str, run_id: str) -> str:
    """
        Compose the run-scoped Nebius VPC name for a neutral network.

        ``vpcs.create`` returns an existing VPC of the same name in the
        project, whoever made it; a run-scoped name keeps two runs (or an
        operator's VPC) from sharing one.

        :param network_name: The neutral network name.
        :param run_id: The provisioning run identifier.

        :returns: The run-scoped VPC name.
    """
    rtnval = run_scoped_name(base=network_name, run_id=run_id,
                             max_length=NEBIUS_NAME_MAX)
    return rtnval


def run_resource_name(*, resource_name: str, run_id: str) -> str:
    """
        Compose the run-scoped Nebius name of a subnet or security group.

        The client looks up subnets and security groups by name per project
        (create-if-missing) and refuses a same-named one in another network,
        so a bare neutral name would collide with another run's (or an
        operator's) object in the same project.

        :param resource_name: The neutral resource name.
        :param run_id: The provisioning run identifier.

        :returns: The run-scoped name.
    """
    rtnval = run_scoped_name(base=resource_name, run_id=run_id,
                             max_length=NEBIUS_NAME_MAX)
    return rtnval


def run_key_name(*, keypair_name: str, run_id: str) -> str:
    """
        Compose the run-scoped name an SSH key is registered under.

        SSH keys are account-wide and carry no labels, so the run-scoped name
        is the only ownership marker: destroy deletes exactly this name.

        :param keypair_name: The neutral key-pair name.
        :param run_id: The provisioning run identifier.

        :returns: The run-scoped key name.
    """
    rtnval = run_scoped_name(base=keypair_name, run_id=run_id,
                             max_length=NEBIUS_NAME_MAX)
    return rtnval


def require_run_owned(*, record: Any, run_id: str, kind: str) -> Any:
    """
        Return a record a create call handed back, refusing one that belongs
        to someone else.

        Nebius create calls are idempotent by name: they return a same-named
        resource that already exists.  One without this run's label is never
        adopted (D42 P2).

        :param record: The record returned by the create call.
        :param run_id: The provisioning run identifier.
        :param kind: The resource kind, for the error message.

        :returns: ``record``.

        :raises: ProvisioningOwnershipError when the record carries another
            (or no) run-id label.
    """
    labels = getattr(record, "labels", None) or {}
    marker = labels.get(RUN_ID_LABEL_KEY, None)
    if marker != run_id:
        raise_foreign_resource_conflict(
            kind=kind, name=getattr(record, "name", None) or "",
            marker=marker, run_id=run_id, venue_name=VENUE_NAME)
    rtnval = record
    return rtnval


# Neutral protocol -> Nebius RuleProtocol (nebius/vpc/v1/security_rule.proto,
# github.com/nebius/api 6d36425: ANY, TCP, UDP, ICMP).  ICMPv6 has no Nebius
# value and is refused by rule_problems instead of widening to ANY.
_PROTOCOL_TOKENS: Dict[str, str] = {
    "tcp": "TCP", "udp": "UDP", "icmp": "ICMP", "all": "ANY", "any": "ANY",
    "-1": "ANY",
}

# Protocols whose rules carry destination ports.
_PORTED_PROTOCOLS = frozenset({"TCP", "UDP"})

# SecurityRule limits (security_rule.proto buf.validate rules).
RULE_MAX_PORTS = 8
RULE_MAX_CIDRS = 8
RULE_PORT_MAX = 65535


def _protocol_value(*, protocol: Any) -> str:
    """
        Return the lower-case neutral protocol token.

        :param protocol: A NetworkProtocol member or its string token.

        :returns: The token, e.g. ``tcp``.
    """
    value = protocol.value if isinstance(protocol, NetworkProtocol) \
        else str(protocol)
    rtnval = value.strip().lower()
    return rtnval


def _protocol_token(*, protocol: Any) -> Optional[str]:
    """
        Map a neutral protocol to the Nebius rule token.

        :param protocol: A NetworkProtocol member or its string token.

        :returns: ``TCP`` / ``UDP`` / ``ICMP`` / ``ANY``, or ``None`` when
            Nebius has no such protocol (``icmpv6``).
    """
    rtnval = _PROTOCOL_TOKENS.get(_protocol_value(protocol=protocol), None)
    return rtnval


def _is_all_ports(*, from_port: int, to_port: int) -> bool:
    """
        Return whether a neutral port range means every port.

        :param from_port: First port.
        :param to_port: Last port.

        :returns: ``True`` for ``0..0`` or a range covering ``1..65535``.
    """
    rtnval = (from_port == 0 and to_port == 0) or \
        (from_port <= 1 and to_port == RULE_PORT_MAX)
    return rtnval


def rule_problems(*, sg: Any) -> List[str]:
    """
        List why a CloudSecurityGroup's rules cannot become Nebius
        SecurityRule resources.

        A Nebius rule lists at most 8 single destination ports and at most 8
        CIDRs (RuleIngress/RuleEgress in nebius/vpc/v1/security_rule.proto);
        a port range is sent as its ports, so a range of more than 8 ports
        (other than all ports) cannot be expressed.  Nebius has no ICMPv6
        protocol, and ports mean nothing for ICMP / all-protocol rules.  The
        client raises a SemanticError for such rules at apply time; this
        check reports them at validate time instead.

        :param sg: The CloudSecurityGroup.

        :returns: One line per problem; empty when every rule maps.
    """
    problems: List[str] = []
    for direction, rules, cidr_attr in (
            ("ingress", sg.ingress_rules or [], "source_cidrs"),
            ("egress", sg.egress_rules or [], "dest_cidrs")):
        for index, rule in enumerate(rules):
            where = "{} rule {}".format(direction, index)
            token = _protocol_token(protocol=rule.protocol)
            if token is None:
                problems.append(
                    "{}: protocol {!r} has no Nebius equivalent (Nebius "
                    "rules allow ANY, TCP, UDP, ICMP).".format(
                        where, _protocol_value(protocol=rule.protocol)))
                continue
            from_port = int(rule.from_port)
            to_port = int(rule.to_port)
            all_ports = _is_all_ports(from_port=from_port, to_port=to_port)
            if token in _PORTED_PROTOCOLS:
                count = to_port - max(from_port, 1) + 1
                if not all_ports and count > RULE_MAX_PORTS:
                    problems.append(
                        "{}: port range {}..{} holds {} ports; a Nebius "
                        "security rule lists at most {} single ports. Split "
                        "the range or open all ports.".format(
                            where, from_port, to_port, count,
                            RULE_MAX_PORTS))
            elif not all_ports:
                problems.append(
                    "{}: protocol {} rules match every port on Nebius; "
                    "use the range 0..0 or 0..65535 (got {}..{}).".format(
                        where, token, from_port, to_port))
            cidrs = getattr(rule, cidr_attr, None) or []
            if len(cidrs) > RULE_MAX_CIDRS:
                problems.append(
                    "{}: {} CIDRs; a Nebius security rule allows at most "
                    "{}.".format(where, len(cidrs), RULE_MAX_CIDRS))
            for cidr in cidrs:
                # RuleIngress.source_cidrs / RuleEgress.destination_cidrs
                # take IPv4 prefixes; the client accepts only strict IPv4
                # networks (no host bits set, no IPv6).
                try:
                    ipaddress.IPv4Network(str(cidr), strict=True)
                except (ValueError, TypeError):
                    problems.append(
                        "{}: CIDR {!r} is not an IPv4 network without host "
                        "bits (e.g. 10.0.0.0/16); Nebius rules take IPv4 "
                        "prefixes only.".format(where, cidr))
    rtnval = problems
    return rtnval


def sg_references(*, sg: Any) -> List[str]:
    """
        List the security-group names a group's rules reference.

        :param sg: The CloudSecurityGroup.

        :returns: Referenced group names.
    """
    out: List[str] = []
    for rule in sg.ingress_rules or []:
        if getattr(rule, "source_sg", None):
            out.append(rule.source_sg)
    for rule in sg.egress_rules or []:
        if getattr(rule, "dest_sg", None):
            out.append(rule.dest_sg)
    rtnval = out
    return rtnval


def _rule_base(*, rule: Any) -> Dict[str, Any]:
    """
        Build the access/protocol/port part of a flat Nebius rule dict.

        The flat dict is the input ``SecurityGroupsGroup.create`` /
        ``set_rules`` convert into a SecurityRuleSpec
        (``nebiussecurityrulespec.rule_spec_of``): a ``from_port``/``to_port``
        range becomes ``destinationPorts``.  Ports are sent only for TCP and
        UDP; ICMP and ANY rules match every port.  Callers check
        :func:`rule_problems` first.

        :param rule: A CloudIngressRule or CloudEgressRule.

        :returns: The partial rule dict.
    """
    token = _protocol_token(protocol=rule.protocol)
    entry: Dict[str, Any] = {"access": "ALLOW", "protocol": token}
    if token in _PORTED_PROTOCOLS:
        entry["from_port"] = int(rule.from_port)
        entry["to_port"] = int(rule.to_port)
    rtnval = entry
    return rtnval


def translate_rules(*, sg: Any, sg_ids: Dict[str, str]
                    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
        Translate a CloudSecurityGroup's rules into Nebius rule dicts.

        :param sg: The CloudSecurityGroup.
        :param sg_ids: Neutral group name -> Nebius group id, for rules that
            reference another group.

        :returns: ``(ingress_rules, egress_rules)``.
    """
    ingress: List[Dict[str, Any]] = []
    for rule in sg.ingress_rules or []:
        entry = _rule_base(rule=rule)
        if rule.source_cidrs:
            entry["source_cidrs"] = list(rule.source_cidrs)
        if getattr(rule, "source_sg", None):
            entry["source_security_group_id"] = sg_ids.get(rule.source_sg)
        if getattr(rule, "description", ""):
            entry["description"] = rule.description
        ingress.append(entry)

    egress: List[Dict[str, Any]] = []
    for rule in sg.egress_rules or []:
        entry = _rule_base(rule=rule)
        if rule.dest_cidrs:
            entry["destination_cidrs"] = list(rule.dest_cidrs)
        if getattr(rule, "dest_sg", None):
            entry["destination_security_group_id"] = sg_ids.get(rule.dest_sg)
        if getattr(rule, "description", ""):
            entry["description"] = rule.description
        egress.append(entry)

    rtnval = (ingress, egress)
    return rtnval


def client_aspects(*, aspects: Any) -> Optional[Any]:
    """
        Pick the aspects to hand a Nebius REST client call.

        The lifecycle verbs receive :class:`ProvisioningAspects`, which carry
        none of the REST behaviour fields the client's transport reads (page
        size, session, polling interval/timeout, re-authentication).  An
        ``AspectsNebius`` passed directly, or carried as
        ``aspects.runner_aspects`` (the Crusoe venue's convention), is
        forwarded; anything else yields ``None`` so the client applies its own
        defaults (D31).

        :param aspects: The aspects the lifecycle verb was called with.

        :returns: An ``AspectsNebius`` or ``None``.
    """
    from ccai.restclient.nebius.aspectsnebius import AspectsNebius

    if isinstance(aspects, AspectsNebius):
        rtnval: Optional[Any] = aspects
        return rtnval

    if isinstance(aspects, dict):
        runner = aspects.get("runner_aspects", None)
    else:
        runner = getattr(aspects, "runner_aspects", None)
    rtnval = runner if isinstance(runner, AspectsNebius) else None
    return rtnval


def wait_for_task(*, handle: Optional[Any], action: str,
                  aspects: Optional[Any] = None) -> None:
    """
        Wait for a Nebius operation handle and check its outcome.

        :param handle: The ``NebiusTaskHandle`` (``None`` when the call had
            nothing to do, e.g. terminating an absent VM).
        :param action: Description of the operation, for error messages.
        :param aspects: The client aspects (see :func:`client_aspects`);
            ``None`` uses the client's polling defaults.

        :raises: NebiusOperationError when the operation did not succeed.
    """
    if handle is None:
        return

    if aspects is None:
        result = handle.wait()
    else:
        result = handle.wait(aspects=aspects)
    state = getattr(result, "state", None)
    state_name = getattr(state, "name", str(state))
    if state_name != "SUCCEEDED":
        err_msg_lines = ["A Nebius operation did not succeed."]
        err_msg_lines.append("ACTION: {}".format(action))
        err_msg_lines.append("STATE: {}".format(state_name))
        err_msg_lines.append("ERROR: {}".format(
            getattr(result, "error", None)))
        err_msg = os.linesep.join(err_msg_lines)
        raise NebiusOperationError(err_msg)
    return


__all__ = ["NEBIUS_NAME_MAX", "RULE_MAX_CIDRS", "RULE_MAX_PORTS",
           "client_aspects", "require_run_owned", "rule_problems",
           "run_key_name", "run_resource_name", "run_vpc_name", "sg_references", "translate_rules",
           "wait_for_task"]
