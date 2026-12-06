"""
    .. module:: securitygroupmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: AWS SecurityGroup manager for the AWS venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional, Tuple

from ccai.restclient.aws.awserror import ClientError

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.aws.awserrors import AwsValidationError
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.aws.awsboto3sessionfactory import (
    AwsBoto3SessionFactory
)
from ccai.provisioning.venues.aws.awsidempotency import (
    owner_filters, tag_dict_from_aws
)
from ccai.provisioning.venues.aws.awstagging import (
    base_resource_tags, tag_specifications, from_aws, RESOURCE_NAME_TAG_KEY
)


def _ingress_to_aws(rule: Any) -> Dict[str, Any]:
    """
        Translate the CIDR part of a CloudIngressRule to ``IpPermissions``
        shape.  A ``source_sg`` reference is authorized separately by
        :meth:`SecurityGroupManager.authorize_group_references` once every
        group of the spec exists (MYT-276).

        :param rule: A CloudIngressRule.

        :returns: A dict in the AWS IpPermissions schema.
    """
    cidrs = list(rule.source_cidrs) if rule.source_cidrs is not None else []
    out = _permission_base(rule=rule)
    out["IpRanges"] = [{"CidrIp": cidr} for cidr in cidrs]
    rtnval = out
    return rtnval


def _egress_to_aws(rule: Any) -> Dict[str, Any]:
    """
        Translate the CIDR part of a CloudEgressRule to ``IpPermissions``
        shape (see :func:`_ingress_to_aws` for ``dest_sg``).

        :param rule: A CloudEgressRule.

        :returns: A dict in the AWS IpPermissions schema.
    """
    cidrs = list(rule.dest_cidrs) if rule.dest_cidrs is not None else []
    out = _permission_base(rule=rule)
    out["IpRanges"] = [{"CidrIp": cidr} for cidr in cidrs]
    rtnval = out
    return rtnval


def _permission_base(*, rule: Any) -> Dict[str, Any]:
    """
        The protocol / port part of an ``IpPermissions`` entry.

        :param rule: A CloudIngressRule or CloudEgressRule.

        :returns: The partial permission dict.
    """
    out: Dict[str, Any] = {}
    out["IpProtocol"] = rule.protocol if rule.protocol != "all" else "-1"
    if rule.protocol != "all":
        out["FromPort"] = rule.from_port
        out["ToPort"] = rule.to_port
    rtnval = out
    return rtnval


def _group_permission(*, rule: Any, group_id: str) -> Dict[str, Any]:
    """
        An ``IpPermissions`` entry whose peer is another security group.

        :param rule: A CloudIngressRule or CloudEgressRule.
        :param group_id: The referenced group's id.

        :returns: A dict in the AWS IpPermissions schema.
    """
    out = _permission_base(rule=rule)
    out["UserIdGroupPairs"] = [{"GroupId": group_id}]
    rtnval = out
    return rtnval


# EC2 creates every new VPC security group with this allow-all IPv4 egress rule.
_DEFAULT_EGRESS_PROTOCOL = "-1"
_DEFAULT_EGRESS_CIDR = "0.0.0.0/0"


def _split_default_egress(*, egress_aws: List[Dict[str, Any]]
                          ) -> Tuple[List[Dict[str, Any]],
                                     Optional[Dict[str, Any]]]:
    """
        Separate the allow-all egress rule EC2 creates with every new group
        from the rest of the requested egress permissions.

        EC2 authorizes a batch atomically: one ``InvalidPermission.Duplicate``
        rejects every permission in the call.  Keeping the default rule out of
        the main batch stops that one expected duplicate from dropping the
        other requested rules.

        :param egress_aws: Egress permissions in the AWS IpPermissions schema.

        :returns: A ``(remaining, default_rule)`` pair.  ``default_rule`` is
                  None when the request does not include the allow-all rule.
    """
    remaining: List[Dict[str, Any]] = []
    default_rule: Optional[Dict[str, Any]] = None

    for permission in egress_aws:
        if permission.get("IpProtocol", "") != _DEFAULT_EGRESS_PROTOCOL:
            remaining.append(permission)
            continue

        found_default = False
        other_ranges: List[Dict[str, Any]] = []
        for ip_range in permission.get("IpRanges", []):
            if ip_range.get("CidrIp", "") == _DEFAULT_EGRESS_CIDR:
                found_default = True
            else:
                other_ranges.append(ip_range)

        if found_default is False:
            remaining.append(permission)
            continue

        default_rule = {
            "IpProtocol": _DEFAULT_EGRESS_PROTOCOL,
            "IpRanges": [{"CidrIp": _DEFAULT_EGRESS_CIDR}],
        }
        if len(other_ranges) > 0:
            trimmed = dict(permission)
            trimmed["IpRanges"] = other_ranges
            remaining.append(trimmed)

    rtnval = (remaining, default_rule)
    return rtnval


class SecurityGroupManager:
    """
        Manager for AWS Security Groups.

        Look up by owner+name; create with declared ingress/egress rules
        attached.  Rule drift is detected as an attribute-mismatch and is
        currently reported as an update intent (apply revokes-then-authorizes
        the listed rules).
    """

    KIND: str = "sg"

    def __init__(self, *, session_factory: AwsBoto3SessionFactory) -> None:
        """
            Construct a SecurityGroupManager.

            :param session_factory: AwsBoto3SessionFactory.
        """
        self._session_factory: AwsBoto3SessionFactory = session_factory
        return

    def _ec2(self) -> Any:
        rtnval = self._session_factory.client(service_name="ec2")
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Dict[str, Any]]:
        """
            Find an existing owned SG by run+name tags.

            :param run_id: Run identifier.
            :param name: Neutral SG name.

            :returns: The describe_security_groups entry or None.
        """
        client = self._ec2()
        filters = owner_filters(run_id=run_id, resource_name=name)
        response = client.describe_security_groups(Filters=filters)
        groups = response.get("SecurityGroups", [])
        if len(groups) == 0:
            rtnval: Optional[Dict[str, Any]] = None
            return rtnval
        rtnval = groups[0]
        return rtnval

    def ensure(self, *, desired: CloudSecurityGroup, run_id: str,
               vpc_id: str,
               default_tags: List[Dict[str, str]],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a Security Group.

            :param desired: Desired CloudSecurityGroup.
            :param run_id: Run identifier.
            :param vpc_id: Parent VPC id.
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the SG.
        """
        client = self._ec2()
        existing = self.find(run_id=run_id, name=desired.name)

        # Only CIDR-sourced parts are authorized here; group references wait
        # for authorize_group_references (MYT-276).  A permission without any
        # peer is never sent.
        ingress_aws = [
            perm for perm in (_ingress_to_aws(r)
                              for r in (desired.ingress_rules or []))
            if len(perm["IpRanges"]) > 0
        ]
        egress_aws = [
            perm for perm in (_egress_to_aws(r)
                              for r in (desired.egress_rules or []))
            if len(perm["IpRanges"]) > 0
        ]

        if existing is None:
            neutral_tags = base_resource_tags(
                run_id=run_id, resource_name=desired.name,
                resource_kind=self.KIND, extra=dict(desired.tags),
                defaults=default_tags,
            )
            tag_specs = tag_specifications(
                resource_type="security-group", neutral_tags=neutral_tags
            )
            created = client.create_security_group(
                GroupName="{}-{}".format(desired.name, run_id),
                Description="ccai SG {}".format(desired.name),
                VpcId=vpc_id,
                TagSpecifications=tag_specs,
            )
            sg_id = created.get("GroupId", "")

            if len(ingress_aws) > 0:
                # The group was created a moment ago with no inbound rules, so
                # there is no duplicate to tolerate; any failure is real.
                client.authorize_security_group_ingress(
                    GroupId=sg_id, IpPermissions=ingress_aws
                )
            declared_egress = list(desired.egress_rules or [])
            if len(declared_egress) > 0:
                remaining_egress, default_egress = _split_default_egress(
                    egress_aws=egress_aws
                )
                if default_egress is None:
                    # MYT-277: EC2 gave the new group an allow-all egress
                    # rule; a declared egress list without allow-all means
                    # "only these", so the default rule is revoked.
                    client.revoke_security_group_egress(
                        GroupId=sg_id,
                        IpPermissions=[{
                            "IpProtocol": _DEFAULT_EGRESS_PROTOCOL,
                            "IpRanges": [{"CidrIp": _DEFAULT_EGRESS_CIDR}],
                        }],
                    )
                if len(remaining_egress) > 0:
                    client.authorize_security_group_egress(
                        GroupId=sg_id, IpPermissions=remaining_egress
                    )
                if default_egress is not None:
                    try:
                        client.authorize_security_group_egress(
                            GroupId=sg_id, IpPermissions=[default_egress]
                        )
                    except ClientError as xcpt:
                        # EC2 already gave the new group this allow-all egress
                        # rule, so it answers InvalidPermission.Duplicate and
                        # the rule is in the requested state.  Any other
                        # error is real.
                        if xcpt.code != "InvalidPermission.Duplicate":
                            raise
            existing = client.describe_security_groups(
                GroupIds=[sg_id]
            ).get("SecurityGroups", [{}])[0]

        sg_id = existing.get("GroupId", "")

        attributes: Dict[str, Any] = {}
        attributes["sg_id"] = sg_id
        attributes["vpc_id"] = vpc_id
        attributes["ingress_count"] = len(ingress_aws)
        attributes["egress_count"] = len(egress_aws)

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=sg_id,
            attributes=attributes,
            tags=from_aws(aws_tags=existing.get("Tags", [])),
        )
        return rtnval

    def authorize_group_references(self, *, desired: CloudSecurityGroup,
                                   sg_id: str, group_ids: Dict[str, str],
                                   aspects: Any) -> None:
        """
            Authorize the rules of a newly created group that name another
            security group (``source_sg`` / ``dest_sg``) as
            ``UserIdGroupPairs`` (MYT-276).  Called after every group of the
            spec exists so forward and mutual references resolve.

            :param desired: The CloudSecurityGroup.
            :param sg_id: Its AWS group id.
            :param group_ids: Map of neutral group name to AWS group id.
            :param aspects: Aspects.

            :raises: AwsValidationError for a reference to an unknown group.
        """
        client = self._ec2()
        ingress: List[Dict[str, Any]] = []
        for rule in desired.ingress_rules or []:
            if rule.source_sg is None or len(rule.source_sg) == 0:
                continue
            ingress.append(_group_permission(
                rule=rule, group_id=self._group_id(
                    name=rule.source_sg, group_ids=group_ids,
                    owner=desired.name)))
        egress: List[Dict[str, Any]] = []
        for rule in desired.egress_rules or []:
            if rule.dest_sg is None or len(rule.dest_sg) == 0:
                continue
            egress.append(_group_permission(
                rule=rule, group_id=self._group_id(
                    name=rule.dest_sg, group_ids=group_ids,
                    owner=desired.name)))
        if len(ingress) > 0:
            client.authorize_security_group_ingress(GroupId=sg_id,
                                                    IpPermissions=ingress)
        if len(egress) > 0:
            client.authorize_security_group_egress(GroupId=sg_id,
                                                   IpPermissions=egress)
        return

    @staticmethod
    def _group_id(*, name: str, group_ids: Dict[str, str], owner: str) -> str:
        """
            Resolve a referenced group name to its AWS id.

            :param name: The referenced neutral group name.
            :param group_ids: Map of neutral group name to AWS group id.
            :param owner: The group whose rule holds the reference.

            :returns: The AWS group id.

            :raises: AwsValidationError
        """
        group_id = group_ids.get(name, "")
        if len(group_id) == 0:
            err_msg_lines = ["A security-group rule references an unknown "
                             "group."]
            err_msg_lines.append("GROUP: {}".format(owner))
            err_msg_lines.append("REFERENCE: {}".format(name))
            err_msg = os.linesep.join(err_msg_lines)
            raise AwsValidationError(err_msg)
        rtnval = group_id
        return rtnval

    def destroy(self, *, run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned SG for the run.

            :param run_id: Run identifier.
            :param aspects: Aspects.
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed SG ids.
        """
        client = self._ec2()
        deleted: List[str] = []
        owner_only = [
            {"Name": "tag:ccai:owned-by",
             "Values": ["codecraftai-provisioning"]},
            {"Name": "tag:ccai:owner", "Values": [run_id]},
        ]
        local_sweep = sweep if sweep is not None else DestroySweep(venue_name="aws")
        response = client.describe_security_groups(Filters=owner_only)
        for group in response.get("SecurityGroups", []):
            gid = group.get("GroupId", "")
            done = local_sweep.attempt(
                step="security group {}".format(gid),
                func=lambda gid=gid: client.delete_security_group(GroupId=gid))
            if done:
                deleted.append(gid)
        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return all owned SGs for the run.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._ec2()
        owner_only = [
            {"Name": "tag:ccai:owned-by",
             "Values": ["codecraftai-provisioning"]},
            {"Name": "tag:ccai:owner", "Values": [run_id]},
        ]
        response = client.describe_security_groups(Filters=owner_only)
        out: List[ProvisionedResource] = []
        for group in response.get("SecurityGroups", []):
            tag_flat = tag_dict_from_aws(aws_tags=group.get("Tags", []))
            name = tag_flat.get(RESOURCE_NAME_TAG_KEY, "")
            if len(name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["sg_id"] = group.get("GroupId", "")
            attributes["vpc_id"] = group.get("VpcId", "")
            entry = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=group.get("GroupId", ""),
                attributes=attributes,
                tags=from_aws(aws_tags=group.get("Tags", [])),
            )
            out.append(entry)
        rtnval = out
        return rtnval
