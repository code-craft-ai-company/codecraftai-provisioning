"""
    .. module:: firewallmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: DigitalOcean Cloud Firewall manager for the DigitalOcean venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional, Tuple


from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.digitalocean.doclient import (
    DigitalOceanClient
)
from ccai.provisioning.venues.digitalocean.dotagtranslator import (
    base_resource_tags, decode_wire, RESOURCE_NAME_TAG_KEY
)
from ccai.provisioning.venues.digitalocean.doerrors import (
    DoValidationError
)
from ccai.provisioning.venues.digitalocean.doidempotency import (
    matches_name, belongs_to_run
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.runscope import (
    run_scoped_name, run_scoped_token
)


#: Firewall name prefix; the run token follows the security-group name.
FIREWALL_NAME_PREFIX = "codecraftai-fw-"
_FIREWALL_NAME_MAX = 255

#: Every address, for the default allow-all egress (MYT-591).
_ALL_ADDRESSES = ["0.0.0.0/0", "::/0"]


def _rule_entries(*, protocol: str, from_port: int, to_port: int,
                  group_name: str) -> List[Tuple[str, Optional[str]]]:
    """
        Map one neutral rule onto DigitalOcean (protocol, ports) entries.

        DigitalOcean firewall rules accept ``tcp`` / ``udp`` / ``icmp``
        only; ICMP rules carry no ports; ``"0"`` opens every port.  ``all``
        expands to tcp + udp + icmp (MYT-591).

        :param protocol: The neutral protocol.
        :param from_port: The first port.
        :param to_port: The last port.
        :param group_name: The security-group name (for errors).

        :returns: A list of (protocol, ports-or-None) tuples.

        :raises: DoValidationError for a protocol DigitalOcean cannot express.
    """
    proto = str(protocol).lower()
    if proto in ("tcp", "udp"):
        ports = "{}".format(from_port)
        if from_port != to_port:
            ports = "{}-{}".format(from_port, to_port)
        if from_port == 0 and to_port in (0, 65535):
            ports = "0"
        rtnval: List[Tuple[str, Optional[str]]] = [(proto, ports)]
        return rtnval
    if proto == "icmp":
        rtnval = [("icmp", None)]
        return rtnval
    if proto in ("all", "-1", "*"):
        rtnval = [("tcp", "0"), ("udp", "0"), ("icmp", None)]
        return rtnval
    err_msg_lines = ["DigitalOcean firewalls support tcp, udp and icmp only."]
    err_msg_lines.append("SECURITY_GROUP: {}".format(group_name))
    err_msg_lines.append("PROTOCOL: {}".format(protocol))
    err_msg = os.linesep.join(err_msg_lines)
    raise DoValidationError(err_msg)


def firewall_rule_errors(*, group: CloudSecurityGroup) -> List[str]:
    """
        List the rules of a group DigitalOcean cannot express (for
        validate()).

        :param group: The neutral CloudSecurityGroup.

        :returns: Problem texts (empty when every rule maps).
    """
    out: List[str] = []
    rules = list(group.ingress_rules or []) + list(group.egress_rules or [])
    for rule in rules:
        proto = str(rule.protocol).lower()
        if proto not in ("tcp", "udp", "icmp", "all", "-1", "*"):
            out.append(("protocol {!r} is not supported by DigitalOcean "
                        "firewalls (tcp, udp, icmp; use 'icmp' for "
                        "ICMPv6)").format(rule.protocol))
    rtnval = out
    return rtnval


def _inbound_rules(*, group: CloudSecurityGroup) -> List[Dict[str, Any]]:
    """
        Translate neutral ingress rules to DigitalOcean inbound rules.

        :param group: The neutral CloudSecurityGroup.

        :returns: A list of DigitalOcean inbound-rule dicts.
    """
    rules: List[Dict[str, Any]] = []
    ingress = group.ingress_rules if group.ingress_rules is not None else []
    for rule in ingress:
        sources: Dict[str, Any] = {}
        cidrs = rule.source_cidrs if rule.source_cidrs is not None else []
        if len(cidrs) > 0:
            sources["addresses"] = list(cidrs)
        for protocol, ports in _rule_entries(
                protocol=rule.protocol, from_port=rule.from_port,
                to_port=rule.to_port, group_name=group.name):
            entry: Dict[str, Any] = {"protocol": protocol,
                                     "sources": dict(sources)}
            if ports is not None:
                entry["ports"] = ports
            rules.append(entry)
    rtnval = rules
    return rtnval


def _outbound_rules(*, group: CloudSecurityGroup) -> List[Dict[str, Any]]:
    """
        Translate neutral egress rules to DigitalOcean outbound rules.

        A DigitalOcean firewall denies whatever no rule allows; a group that
        declares no egress keeps outbound traffic open (tcp/udp/icmp to every
        address), as on the other venues (MYT-591).

        :param group: The neutral CloudSecurityGroup.

        :returns: A list of DigitalOcean outbound-rule dicts.
    """
    rules: List[Dict[str, Any]] = []
    egress = group.egress_rules if group.egress_rules is not None else []
    if len(egress) == 0:
        for protocol, ports in (("tcp", "0"), ("udp", "0"), ("icmp", None)):
            entry: Dict[str, Any] = {
                "protocol": protocol,
                "destinations": {"addresses": list(_ALL_ADDRESSES)},
            }
            if ports is not None:
                entry["ports"] = ports
            rules.append(entry)
        rtnval = rules
        return rtnval
    for rule in egress:
        destinations: Dict[str, Any] = {}
        cidrs = rule.dest_cidrs if rule.dest_cidrs is not None else []
        if len(cidrs) > 0:
            destinations["addresses"] = list(cidrs)
        for protocol, ports in _rule_entries(
                protocol=rule.protocol, from_port=rule.from_port,
                to_port=rule.to_port, group_name=group.name):
            entry = {"protocol": protocol,
                     "destinations": dict(destinations)}
            if ports is not None:
                entry["ports"] = ports
            rules.append(entry)
    rtnval = rules
    return rtnval



from ccai.provisioning.venues.digitalocean.dopagination import (
    collect_all_pages
)

class FirewallManager:
    """
        Manager for DigitalOcean Cloud Firewalls.

        A firewall's ``tags`` are its droplet-target tags, so ownership is
        never written there (MYT-161): a run's firewall is named
        ``codecraftai-fw-<group>-<run token>``.  Firewalls of earlier
        releases (ownership tags) are still matched (D42 P1).
    """

    KIND: str = "sg"

    def __init__(self, *, client: DigitalOceanClient) -> None:
        """
            Construct a FirewallManager.

            :param client: DigitalOceanClient.
        """
        self._client: DigitalOceanClient = client
        return

    def _all_firewalls(self) -> List[Dict[str, Any]]:
        """
            List every firewall visible to the account.

            :returns: A list of firewall dicts.
        """
        rtnval = collect_all_pages(
            list_fn=self._client.firewalls.list, data_key="firewalls",
        )
        return rtnval

    @staticmethod
    def firewall_name(*, run_id: str, name: str) -> str:
        """
            Return the run-scoped DigitalOcean firewall name of a group.

            :param run_id: Run identifier.
            :param name: Neutral security-group name.

            :returns: ``codecraftai-fw-<name>-<run token>``.
        """
        rtnval = run_scoped_name(base=FIREWALL_NAME_PREFIX + name,
                                 run_id=run_id,
                                 max_length=_FIREWALL_NAME_MAX)
        return rtnval

    @staticmethod
    def _is_run_firewall(*, firewall: Dict[str, Any], run_id: str) -> bool:
        """
            Report whether a firewall belongs to the run (run-scoped name,
            or the legacy ownership tags).

            :param firewall: The DigitalOcean firewall dict.
            :param run_id: Run identifier.

            :returns: True when the firewall is the run's.
        """
        name = firewall.get("name", "") or ""
        suffix = "-{}".format(run_scoped_token(run_id=run_id))
        if name.startswith(FIREWALL_NAME_PREFIX) and name.endswith(suffix):
            rtnval = True
            return rtnval
        rtnval = belongs_to_run(do_tags=firewall.get("tags", []),
                                run_id=run_id)
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Dict[str, Any]]:
        """
            Find the run's firewall for a security group.

            :param run_id: Run identifier.
            :param name: Neutral security-group name.

            :returns: The firewall dict, or None.
        """
        wanted = self.firewall_name(run_id=run_id, name=name)
        for firewall in self._all_firewalls():
            if firewall.get("name", "") == wanted:
                rtnval: Optional[Dict[str, Any]] = firewall
                return rtnval
            do_tags = firewall.get("tags", [])
            if matches_name(do_tags=do_tags, run_id=run_id,
                            resource_name=name):
                rtnval = firewall
                return rtnval
        rtnval = None
        return rtnval

    def matches(self, *, existing: Dict[str, Any],
                desired: CloudSecurityGroup,
                droplet_ids: Optional[List[Any]] = None) -> bool:
        """
            Compare an existing firewall to the desired CloudSecurityGroup.

            :param existing: DigitalOcean firewall dict.
            :param desired: Desired CloudSecurityGroup.
            :param droplet_ids: Optional droplet ids the firewall must cover.

            :returns: True when the inbound + outbound rule sets (and the
                droplet set, when given) match.
        """
        if droplet_ids is not None:
            existing_ids = sorted(str(dev) for dev in
                                  (existing.get("droplet_ids", []) or []))
            if existing_ids != sorted(str(dev) for dev in droplet_ids):
                rtnval = False
                return rtnval
        desired_in = _inbound_rules(group=desired)
        desired_out = _outbound_rules(group=desired)
        existing_in = existing.get("inbound_rules", []) or []
        existing_out = existing.get("outbound_rules", []) or []

        in_match = self._rules_equal(left=desired_in, right=existing_in,
                                     ref_key="sources")
        out_match = self._rules_equal(left=desired_out, right=existing_out,
                                      ref_key="destinations")
        rtnval = in_match and out_match
        return rtnval

    @staticmethod
    def _rules_equal(*, left: List[Dict[str, Any]],
                     right: List[Dict[str, Any]], ref_key: str) -> bool:
        """
            Compare two firewall rule lists for set equality.

            :param left: The desired rule list.
            :param right: The existing rule list.
            :param ref_key: Either ``sources`` or ``destinations``.

            :returns: True when the rule sets are equal.
        """
        def _norm(rule: Dict[str, Any]) -> tuple:
            ref = rule.get(ref_key, {}) or {}
            addresses = tuple(sorted(ref.get("addresses", []) or []))
            ports = str(rule.get("ports", "") or "")
            if rule.get("protocol", "") == "icmp":
                # DigitalOcean reports "0" for ICMP rules.
                ports = ""
            return (rule.get("protocol", ""), ports, addresses)

        left_norm = sorted(_norm(rule) for rule in left)
        right_norm = sorted(_norm(rule) for rule in right)
        rtnval = left_norm == right_norm
        return rtnval

    def ensure(self, *, desired: CloudSecurityGroup, run_id: str,
               default_tags: List[Dict[str, str]],
               droplet_ids: Optional[List[int]] = None,
               aspects: Any = None) -> ProvisionedResource:
        """
            Match-then-act create-or-update for a Cloud Firewall.

            :param desired: Desired CloudSecurityGroup.
            :param run_id: Run identifier.
            :param default_tags: Venue default tags.
            :param droplet_ids: Optional droplet ids to attach.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the firewall.
        """
        existing = self.find(run_id=run_id, name=desired.name)
        neutral_tags = base_resource_tags(
            run_id=run_id, resource_name=desired.name,
            resource_kind=self.KIND, extra=dict(desired.tags),
            defaults=default_tags,
        )
        effective_droplets = droplet_ids if droplet_ids is not None else []

        # 'tags' on a firewall selects the droplets it applies to: no
        # ownership tags are sent (MYT-161); ownership is in the name.
        body: Dict[str, Any] = {
            "name": self.firewall_name(run_id=run_id, name=desired.name),
            "inbound_rules": _inbound_rules(group=desired),
            "outbound_rules": _outbound_rules(group=desired),
            "tags": [],
            "droplet_ids": list(effective_droplets),
        }

        if existing is None:
            created = self._client.firewalls.create(body=body)
            existing = created.get("firewall", {})
        elif not self.matches(existing=existing, desired=desired,
                              droplet_ids=droplet_ids):
            firewall_id = existing.get("id", "")
            updated = self._client.firewalls.update(firewall_id=firewall_id,
                                                    body=body)
            existing = updated.get("firewall", existing)

        attributes: Dict[str, Any] = {}
        attributes["firewall_id"] = existing.get("id", "")

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name,
            venue_id=str(existing.get("id", "")),
            attributes=attributes, tags=neutral_tags,
        )
        return rtnval

    def destroy(self, *, run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned firewall for the run.

            :param run_id: Run identifier.
            :param aspects: Aspects.

            :returns: List of destroyed firewall ids.
        """
        own_sweep = sweep is None
        if sweep is None:
            sweep = DestroySweep(venue_name="digitalocean")
        deleted: List[str] = []
        for firewall in self._all_firewalls():
            if not self._is_run_firewall(firewall=firewall, run_id=run_id):
                continue
            firewall_id = firewall.get("id", "")

            def _delete(fw_id: Any = firewall_id) -> None:
                self._client.firewalls.delete(firewall_id=fw_id)
                deleted.append(str(fw_id))
                return

            sweep.run(step="firewall {}".format(firewall_id), func=_delete)
        if own_sweep is True:
            sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return all owned firewalls for the run as ProvisionedResources.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        out: List[ProvisionedResource] = []
        suffix = "-{}".format(run_scoped_token(run_id=run_id))
        for firewall in self._all_firewalls():
            if not self._is_run_firewall(firewall=firewall, run_id=run_id):
                continue
            do_tags = firewall.get("tags", [])
            fw_name = firewall.get("name", "") or ""
            if fw_name.startswith(FIREWALL_NAME_PREFIX) \
                    and fw_name.endswith(suffix):
                name = fw_name[len(FIREWALL_NAME_PREFIX):-len(suffix)]
            else:
                flat = decode_wire(do_tags=do_tags)
                name = flat.get(RESOURCE_NAME_TAG_KEY, "")
            if len(name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["firewall_id"] = firewall.get("id", "")
            entry = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=str(firewall.get("id", "")),
                attributes=attributes, tags=decode_wire(do_tags=do_tags),
            )
            out.append(entry)
        rtnval = out
        return rtnval
