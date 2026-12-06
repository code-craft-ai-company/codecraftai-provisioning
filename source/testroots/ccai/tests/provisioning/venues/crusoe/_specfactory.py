"""
    .. module:: _specfactory
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Helpers building CrusoeSpec instances for the venue tests.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import List, Optional

from ccai.interfaces.cloudacceleratorspec import (
    CloudAcceleratorSpec
)
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.cloudinterconnect import (
    CloudInterconnect
)
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudstoragevolume import (
    CloudStorageVolume
)
from ccai.provisioning.model.cloud.cloudsubnet import CloudSubnet
from ccai.interfaces.vpnjoinspec import VPNJoinSpec

from ccai.provisioning.venues.crusoe.crusoespec import CrusoeSpec


def basic_spec(*, with_vpn: bool = False,
               accelerators: Optional[List[CloudAcceleratorSpec]] = None,
               interconnect: Optional[CloudInterconnect] = None,
               instance_size: str = "c1.small",
               with_security_group: bool = True) -> CrusoeSpec:
    """
        Build a baseline CrusoeSpec with one VPC + subnet + SG + keypair +
        instance + volume.

        :param with_vpn: When True the instance carries a Tailscale VPN join.
        :param accelerators: Optional accelerator list for the instance.
        :param interconnect: Optional interconnect for the instance.
        :param instance_size: The instance size hint.
        :param with_security_group: When False the spec declares (and the
            instance names) no security group; validate rejects them while
            restclient-crusoe has no security-group API (NEW-B1, D42 P4).


        :returns: A CrusoeSpec.
    """
    network = CloudNetwork(name="vpc-a", cidr="10.0.0.0/16",
                           region="us-east1")
    subnet = CloudSubnet(name="sub-a", network="vpc-a", cidr="10.0.1.0/24",
                         zone="us-east1-a", public=True)
    rule = CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                            source_cidrs=["0.0.0.0/0"])
    sg = CloudSecurityGroup(name="sg-a", network="vpc-a",
                            ingress_rules=[rule])
    keypair = CloudKeyPair(name="kp-a",
                           public_key_material="ssh-ed25519 AAAA test")
    image = CloudImage(family="ubuntu", version="22.04", architecture="x86_64")

    vpn_join = None
    if with_vpn is True:
        vpn_join = VPNJoinSpec(provider="tailscale",
                               control_plane_credential="ts-cred",
                               hostname_template="{name}",
                               advertise_tags=["tag:test"])

    instance = CloudInstance(name="node-0", profile_ref="gpu",
                             image=image, size=instance_size, subnet="sub-a",
                             security_groups=(["sg-a"] if with_security_group
                                              is True else []),
                             keypair="kp-a",
                             accelerators=accelerators,
                             interconnect=interconnect,
                             vpn_join=vpn_join)

    volume = CloudStorageVolume(name="vol-0", size_gb=100, storage_class="standard",
                                attached_to="node-0")

    rtnval = CrusoeSpec(networks=[network], subnets=[subnet],
                        security_groups=([sg] if with_security_group is True
                                         else []),
                        keypairs=[keypair],
                        instances=[instance], volumes=[volume])
    return rtnval
