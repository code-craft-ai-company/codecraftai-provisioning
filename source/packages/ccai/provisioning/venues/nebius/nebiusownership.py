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


def _protocol_token(*, protocol: Any) -> str:
    """
        Map a neutral protocol to the Nebius rule token.

        :param protocol: A NetworkProtocol member or its string token.

        :returns: ``TCP`` / ``UDP`` / ``ICMP`` / ``ANY``.
    """
    value = protocol.value if isinstance(protocol, NetworkProtocol) \
        else str(protocol)
    value = value.strip().lower()
    if value in ("tcp", "udp", "icmp"):
        rtnval = value.upper()
        return rtnval
    rtnval = "ANY"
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
        entry: Dict[str, Any] = {
            "access": "ALLOW",
            "protocol": _protocol_token(protocol=rule.protocol),
            "from_port": int(rule.from_port),
            "to_port": int(rule.to_port),
        }
        if rule.source_cidrs:
            entry["source_cidrs"] = list(rule.source_cidrs)
        if getattr(rule, "source_sg", None):
            entry["source_security_group_id"] = sg_ids.get(rule.source_sg)
        if getattr(rule, "description", ""):
            entry["description"] = rule.description
        ingress.append(entry)

    egress: List[Dict[str, Any]] = []
    for rule in sg.egress_rules or []:
        entry = {
            "access": "ALLOW",
            "protocol": _protocol_token(protocol=rule.protocol),
            "from_port": int(rule.from_port),
            "to_port": int(rule.to_port),
        }
        if rule.dest_cidrs:
            entry["destination_cidrs"] = list(rule.dest_cidrs)
        if getattr(rule, "dest_sg", None):
            entry["destination_security_group_id"] = sg_ids.get(rule.dest_sg)
        if getattr(rule, "description", ""):
            entry["description"] = rule.description
        egress.append(entry)

    rtnval = (ingress, egress)
    return rtnval


def wait_for_task(*, handle: Optional[Any], action: str) -> None:
    """
        Wait for a Nebius operation handle and check its outcome.

        :param handle: The ``NebiusTaskHandle`` (``None`` when the call had
            nothing to do, e.g. terminating an absent VM).
        :param action: Description of the operation, for error messages.

        :raises: NebiusOperationError when the operation did not succeed.
    """
    if handle is None:
        return

    result = handle.wait()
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


__all__ = ["NEBIUS_NAME_MAX", "require_run_owned", "run_key_name",
           "run_vpc_name", "sg_references", "translate_rules",
           "wait_for_task"]
