"""
    .. module:: networkmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: AWS VPC + IGW + RouteTable manager for the AWS venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.aws.awsboto3sessionfactory import (
    AwsBoto3SessionFactory
)
from ccai.provisioning.venues.aws.awsidempotency import (
    owner_filters,
    tag_dict_from_aws,
)
from ccai.provisioning.venues.aws.awstagging import (
    base_resource_tags, tag_specifications, RESOURCE_NAME_TAG_KEY
)


class NetworkManager:
    """
        Manager for AWS VPCs.

        VPCs are tagged with the venue owner/run/name tag triple.  Idempotent
        ``ensure`` is done by tag lookup; an existing tagged VPC is reused.
    """

    KIND: str = "network"
    RESOURCE_TYPE: str = "vpc"

    def __init__(self, *, session_factory: AwsBoto3SessionFactory) -> None:
        """
            Construct a NetworkManager.

            :param session_factory: AwsBoto3SessionFactory.
        """
        self._session_factory: AwsBoto3SessionFactory = session_factory
        return

    def _ec2(self) -> Any:
        """
            Return the EC2 boto3 client.

            :returns: A boto3 EC2 client.
        """
        rtnval = self._session_factory.client(service_name="ec2")
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Dict[str, Any]]:
        """
            Find an existing owned VPC by run+name tags.

            :param run_id: Run identifier.
            :param name: Neutral network name.

            :returns: The describe_vpcs ``Vpc`` dict, or None.
        """
        client = self._ec2()
        filters = owner_filters(run_id=run_id, resource_name=name)
        response = client.describe_vpcs(Filters=filters)
        vpcs = response.get("Vpcs", [])
        if len(vpcs) == 0:
            rtnval: Optional[Dict[str, Any]] = None
            return rtnval
        rtnval = vpcs[0]
        return rtnval

    def matches(self, *, existing: Dict[str, Any],
                desired: CloudNetwork) -> bool:
        """
            Compare an existing VPC to the desired CloudNetwork.

            :param existing: AWS describe_vpcs entry.
            :param desired: Desired CloudNetwork.

            :returns: True when the CIDR matches.
        """
        cidr_match = existing.get("CidrBlock", None) == desired.cidr
        rtnval = cidr_match
        return rtnval

    def ensure(self, *, desired: CloudNetwork, run_id: str,
               default_tags: List[Dict[str, str]],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a VPC plus its IGW.

            :param desired: Desired CloudNetwork.
            :param run_id: Run identifier (used for owner tagging).
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the VPC.
        """
        client = self._ec2()
        existing = self.find(run_id=run_id, name=desired.name)

        if existing is None:
            neutral_tags = base_resource_tags(
                run_id=run_id, resource_name=desired.name,
                resource_kind=self.KIND, extra=dict(desired.tags),
                defaults=default_tags,
            )
            tag_specs = tag_specifications(
                resource_type=self.RESOURCE_TYPE, neutral_tags=neutral_tags
            )
            created = client.create_vpc(
                CidrBlock=desired.cidr,
                TagSpecifications=tag_specs,
            )
            vpc = created.get("Vpc", {})
            existing = vpc

        vpc_id = existing.get("VpcId", "")

        # Idempotently ensure an Internet Gateway + attachment.
        igw_id = self._ensure_igw(run_id=run_id, network_name=desired.name,
                                  vpc_id=vpc_id, default_tags=default_tags)

        # Build the attributes payload.
        attributes: Dict[str, Any] = {}
        attributes["vpc_id"] = vpc_id
        attributes["cidr"] = existing.get("CidrBlock", desired.cidr)
        attributes["region"] = desired.region
        attributes["igw_id"] = igw_id

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=vpc_id,
            attributes=attributes,
            tags=self._neutral_tag_list_from_existing(existing=existing),
        )
        return rtnval

    def _ensure_igw(self, *, run_id: str, network_name: str, vpc_id: str,
                    default_tags: List[Dict[str, str]]) -> str:
        """
            Create or reuse an Internet Gateway attached to the VPC.

            :param run_id: Run identifier.
            :param network_name: Neutral network name.
            :param vpc_id: AWS VPC id to attach to.
            :param default_tags: Venue default tags.

            :returns: The Internet Gateway id.
        """
        client = self._ec2()
        igw_name = "{}-igw".format(network_name)
        filters = owner_filters(run_id=run_id, resource_name=igw_name)
        response = client.describe_internet_gateways(Filters=filters)
        gateways = response.get("InternetGateways", [])
        if len(gateways) > 0:
            existing_igw = gateways[0]
            igw_id = existing_igw.get("InternetGatewayId", "")
            attachments = existing_igw.get("Attachments", [])
            attached = False
            for entry in attachments:
                if entry.get("VpcId", "") == vpc_id:
                    attached = True
            if attached is False:
                client.attach_internet_gateway(InternetGatewayId=igw_id,
                                               VpcId=vpc_id)
            rtnval = igw_id
            return rtnval

        neutral_tags = base_resource_tags(
            run_id=run_id, resource_name=igw_name,
            resource_kind="internet_gateway", defaults=default_tags,
        )
        tag_specs = tag_specifications(
            resource_type="internet-gateway", neutral_tags=neutral_tags
        )
        created = client.create_internet_gateway(TagSpecifications=tag_specs)
        igw_id = created.get("InternetGateway", {}).get("InternetGatewayId",
                                                        "")
        client.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
        rtnval = igw_id
        return rtnval

    def destroy(self, *, run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned VPC + IGW for the run.

            :param run_id: Run identifier.
            :param aspects: Aspects.
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed VPC ids.
        """
        client = self._ec2()
        deleted: List[str] = []
        local_sweep = sweep if sweep is not None else DestroySweep(venue_name="aws")

        # Detach + delete IGWs first.
        owner_only = [
            {"Name": "tag:ccai:owned-by",
             "Values": ["codecraftai-provisioning"]},
            {"Name": "tag:ccai:owner", "Values": [run_id]},
        ]
        igw_resp = client.describe_internet_gateways(Filters=owner_only)
        for igw in igw_resp.get("InternetGateways", []):
            igw_id = igw.get("InternetGatewayId", "")
            for entry in igw.get("Attachments", []):
                attached_vpc = entry.get("VpcId", "")
                if len(attached_vpc) > 0:
                    try:
                        client.detach_internet_gateway(
                            InternetGatewayId=igw_id, VpcId=attached_vpc
                        )
                    except Exception:
                        # Best-effort detach; the internet gateway may already be
                        # detached, and the delete below is attempted either way.
                        pass
            local_sweep.run(
                step="internet gateway {}".format(igw_id),
                func=lambda igw_id=igw_id: client.delete_internet_gateway(
                    InternetGatewayId=igw_id))

        vpc_resp = client.describe_vpcs(Filters=owner_only)
        for vpc in vpc_resp.get("Vpcs", []):
            vpc_id = vpc.get("VpcId", "")
            done = local_sweep.attempt(
                step="vpc {}".format(vpc_id),
                func=lambda vpc_id=vpc_id: client.delete_vpc(VpcId=vpc_id))
            if done:
                deleted.append(vpc_id)

        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return all owned VPCs for the run as ProvisionedResources.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._ec2()
        owner_only = [
            {"Name": "tag:ccai:owned-by",
             "Values": ["codecraftai-provisioning"]},
            {"Name": "tag:ccai:owner", "Values": [run_id]},
        ]
        response = client.describe_vpcs(Filters=owner_only)
        out: List[ProvisionedResource] = []
        for vpc in response.get("Vpcs", []):
            tag_flat = tag_dict_from_aws(aws_tags=vpc.get("Tags", []))
            name = tag_flat.get(RESOURCE_NAME_TAG_KEY, "")
            if len(name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["vpc_id"] = vpc.get("VpcId", "")
            attributes["cidr"] = vpc.get("CidrBlock", "")
            entry = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=vpc.get("VpcId", ""),
                attributes=attributes,
                tags=self._neutral_tag_list_from_existing(existing=vpc),
            )
            out.append(entry)
        rtnval = out
        return rtnval

    @staticmethod
    def _neutral_tag_list_from_existing(*, existing: Dict[str, Any]
                                        ) -> List[Dict[str, str]]:
        """
            Reconstruct neutral tags from an AWS resource describe entry.

            :param existing: AWS describe entry.

            :returns: A list of single-entry neutral tag dicts.
        """
        from ccai.provisioning.venues.aws.awstagging import from_aws
        rtnval = from_aws(aws_tags=existing.get("Tags", []))
        return rtnval
