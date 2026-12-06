"""
    .. module:: firewallmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: GCP firewall rule manager for the Google venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.google.gcpoperations import (
    resource_or_none, wait_for_operation
)
from ccai.provisioning.venues.google.gcpsessionfactory import (
    GcpSessionFactory, SERVICE_COMPUTE
)
from ccai.provisioning.venues.google.gcpidempotency import (
    belongs_to_run
)
from ccai.provisioning.venues.google.gcperrors import GcpValidationError
from ccai.provisioning.venues.google.gcptagging import (
    from_labels, owner_description, owner_resource_name, parse_owner_labels
)
from ccai.provisioning.venues.runscope import run_scoped_name


# Protocols whose firewall entries take ``ports`` (MYT-415).
_PORTED_PROTOCOLS = frozenset({"tcp", "udp", "sctp"})

# Neutral protocol -> GCP ``IPProtocol``; icmpv6 is IP protocol 58.
_PROTOCOL_MAP: Dict[str, str] = {
    "tcp": "tcp", "udp": "udp", "icmp": "icmp", "icmpv6": "58",
    "all": "all", "sctp": "sctp",
}

# GCP network tags: 1..63 characters, [a-z0-9-], starting with a letter.
_NETWORK_TAG_MAX = 63


def _ingress_rule_to_firewall_allowed(rule: Any) -> Dict[str, Any]:
    """
        Translate a CloudIngressRule / CloudEgressRule to a GCP firewall
        ``allowed`` entry, using the REST field names (NEW-A3).

        :param rule: A CloudIngressRule or CloudEgressRule.

        :returns: A dict in the GCP firewall ``allowed`` schema.

        :raises: GcpValidationError for a protocol GCP cannot express.
    """
    protocol = _PROTOCOL_MAP.get(rule.protocol, None)
    if protocol is None:
        err_msg_lines = ["GCP firewall rules cannot express this protocol."]
        err_msg_lines.append("PROTOCOL: {}".format(rule.protocol))
        err_msg = os.linesep.join(err_msg_lines)
        raise GcpValidationError(err_msg)
    out: Dict[str, Any] = {"IPProtocol": protocol}
    if rule.protocol in _PORTED_PROTOCOLS:
        if rule.from_port == rule.to_port:
            out["ports"] = [str(rule.from_port)]
        else:
            out["ports"] = ["{}-{}".format(rule.from_port, rule.to_port)]
    rtnval = out
    return rtnval


def security_group_tag(*, run_id: str, name: str) -> str:
    """
        The network tag that marks an instance as a member of a security
        group (MYT-225 / MYT-276): rules target it, and ``source_sg`` rules
        use it as their source.

        :param run_id: Run identifier.
        :param name: Neutral security group name.

        :returns: A GCP network tag.
    """
    safe = "".join(ch if ch.isalnum() else "-" for ch in name.lower())
    base = "ccai-sg-{}".format(safe).rstrip("-")
    rtnval = run_scoped_name(base=base, run_id=run_id,
                             max_length=_NETWORK_TAG_MAX)
    return rtnval


def firewall_rule_errors(*, security_group: Any) -> List[Dict[str, str]]:
    """
        Validate-time check of what a GCP firewall can express.

        :param security_group: A CloudSecurityGroup.

        :returns: Error records ``{"resource", "error"}``.
    """
    errors: List[Dict[str, str]] = []
    rules = list(security_group.ingress_rules or []) + \
        list(security_group.egress_rules or [])
    for rule in rules:
        if rule.protocol not in _PROTOCOL_MAP:
            errors.append({
                "resource": security_group.name,
                "error": "GCP firewall cannot express protocol {!r}.".format(
                    rule.protocol),
            })
    for rule in security_group.egress_rules or []:
        if rule.dest_sg is not None and len(rule.dest_sg) > 0:
            errors.append({
                "resource": security_group.name,
                "error": ("dest_sg {!r} is not supported on venue gcp "
                          "(egress firewall rules filter by destination "
                          "range only); use dest_cidrs.").format(
                              rule.dest_sg),
            })
    rtnval = errors
    return rtnval


class FirewallManager:
    """
        Manager for GCP firewall rules.

        GCP firewall is network-scoped, not instance-scoped: a neutral
        :class:`CloudSecurityGroup` is realised as one firewall rule per
        ingress entry, all targeting the parent VPC network.  Source CIDRs
        come from each rule's ``source_cidrs``.  Firewall rules have no
        ``labels`` field, so ownership and the neutral name are carried in the
        ``description`` field.
    """

    KIND: str = "firewall"

    def __init__(self, *, session_factory: GcpSessionFactory) -> None:
        """
            Construct a FirewallManager.

            :param session_factory: GcpSessionFactory.
        """
        self._session_factory: GcpSessionFactory = session_factory
        return

    def _client(self) -> Any:
        """
            Return the compute ``firewalls`` sub-client.

            :returns: The firewalls sub-client.
        """
        compute = self._session_factory.client(service_name=SERVICE_COMPUTE)
        rtnval = compute["firewalls"]
        return rtnval

    def _gcp_name(self, *, run_id: str, sg_name: str, index: Any) -> str:
        """
            Build the GCP-side firewall rule name.

            :param run_id: Run identifier.
            :param sg_name: Neutral security group name.
            :param index: Ingress rule index (``e<n>`` for egress).

            :returns: A GCP-conformant firewall rule name.
        """
        rtnval = "codecraftai-{}-{}-{}".format(run_id, sg_name, index).lower()
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Any]:
        """
            Find an existing owned firewall rule by run+name.

            :param run_id: Run identifier.
            :param name: Neutral security group name.

            :returns: The first firewall rule resource, or None.
        """
        for entry in self.list_raw(run_id=run_id):
            if owner_resource_name(description=entry.description) == name:
                rtnval: Optional[Any] = entry
                return rtnval
        rtnval = None
        return rtnval

    def ensure(self, *, desired: CloudSecurityGroup, run_id: str,
               network_self_link: str,
               default_tags: List[Dict[str, str]],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a security group's firewall.

            One firewall rule is created per ingress entry.

            :param desired: Desired CloudSecurityGroup.
            :param run_id: Run identifier.
            :param network_self_link: Parent VPC network self-link.
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the firewall rule set.
        """
        client = self._client()
        project = self._session_factory.project

        description = owner_description(
            run_id=run_id, resource_name=desired.name,
            resource_kind=self.KIND, extra=dict(desired.tags),
            defaults=default_tags,
        )
        # MYT-225: every rule targets only the instances that are members
        # of this group (network tag), not the whole network.
        target_tag = security_group_tag(run_id=run_id, name=desired.name)

        bodies: List[Dict[str, Any]] = []
        for index, rule in enumerate(desired.ingress_rules or []):
            source_cidrs = list(rule.source_cidrs or [])
            body: Dict[str, Any] = {
                "name": self._gcp_name(run_id=run_id, sg_name=desired.name,
                                       index=index),
                "network": network_self_link,
                "direction": "INGRESS",
                "allowed": [_ingress_rule_to_firewall_allowed(rule)],
                "targetTags": [target_tag],
                "description": description,
            }
            if len(source_cidrs) > 0:
                body["sourceRanges"] = source_cidrs
            # MYT-276: a group source becomes that group's network tag;
            # a rule is never sent without a source filter.
            if rule.source_sg is not None and len(rule.source_sg) > 0:
                body["sourceTags"] = [security_group_tag(
                    run_id=run_id, name=rule.source_sg)]
            bodies.append(body)
        # MYT-415: egress rules are rendered too.
        for index, rule in enumerate(desired.egress_rules or []):
            bodies.append({
                "name": self._gcp_name(run_id=run_id, sg_name=desired.name,
                                       index="e{}".format(index)),
                "network": network_self_link,
                "direction": "EGRESS",
                "allowed": [_ingress_rule_to_firewall_allowed(rule)],
                "destinationRanges": list(rule.dest_cidrs or []),
                "targetTags": [target_tag],
                "description": description,
            })

        rule_names: List[str] = []
        for body in bodies:
            gcp_name = body["name"]
            rule_names.append(gcp_name)
            existing = resource_or_none(fetch=client.get, project=project,
                                        firewall=gcp_name)
            if existing is not None:
                existing_labels = parse_owner_labels(
                    description=existing.description
                )
                if belongs_to_run(labels=existing_labels, run_id=run_id):
                    continue
            operation = client.insert(project=project,
                                      firewall_resource=body)
            wait_for_operation(operation=operation, aspects=aspects)

        first_name = rule_names[0] if len(rule_names) > 0 else (
            "codecraftai-{}-{}-0".format(run_id, desired.name).lower()
        )
        attributes: Dict[str, Any] = {}
        attributes["firewall_names"] = rule_names
        attributes["network"] = network_self_link
        attributes["target_tag"] = target_tag

        existing_first = resource_or_none(fetch=client.get, project=project,
                                          firewall=first_name)
        if existing_first is not None:
            tag_source = parse_owner_labels(
                description=existing_first.description
            )
        else:
            tag_source = None
        if tag_source is None:
            tag_source = {}

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=first_name,
            attributes=attributes,
            tags=from_labels(labels=tag_source),
        )
        return rtnval

    def destroy(self, *, run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned firewall rule for the run.

            :param run_id: Run identifier.
            :param aspects: Aspects (bound the operation waits).
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed firewall rule names.
        """
        client = self._client()
        project = self._session_factory.project
        deleted: List[str] = []
        local_sweep = sweep if sweep is not None else DestroySweep(
            venue_name="gcp")
        for entry in self.list_raw(run_id=run_id):
            gcp_name = entry.name
            if len(gcp_name) == 0:
                continue
            done = local_sweep.attempt(
                step="{} {}".format(self.KIND, gcp_name),
                func=lambda gcp_name=gcp_name, entry=entry: wait_for_operation(
                    operation=client.delete(
                        project=project,
                        firewall=gcp_name,
                    ),
                    aspects=aspects))
            if done:
                deleted.append(gcp_name)
        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_raw(self, *, run_id: str) -> List[Any]:
        """
            Return raw owned firewall rule resources for the run.

            :param run_id: Run identifier.

            :returns: List of firewall rule resources.
        """
        client = self._client()
        project = self._session_factory.project
        out: List[Any] = []
        for entry in client.list(project=project):
            labels = parse_owner_labels(description=entry.description)
            if belongs_to_run(labels=labels, run_id=run_id):
                out.append(entry)
        rtnval = out
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return all owned firewall rules for the run.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries (one per rule).
        """
        out: List[ProvisionedResource] = []
        for entry in self.list_raw(run_id=run_id):
            labels = parse_owner_labels(description=entry.description)
            if labels is None:
                labels = {}
            name = owner_resource_name(
                description=getattr(entry, "description", None),
                labels=labels)
            if len(name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["gcp_name"] = entry.name
            resource = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=entry.name,
                attributes=attributes,
                tags=from_labels(labels=labels),
            )
            out.append(resource)
        rtnval = out
        return rtnval
