"""
    .. module:: nebiusspec
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: NebiusSpec — venue-scoped bundle of neutral resources for
        Nebius.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import List, Optional

from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.provisioning.model.cloud.cloudloadbalancer import (
    CloudLoadBalancer
)
from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
from ccai.provisioning.model.cloud.cloudobjectbucket import (
    CloudObjectBucket
)
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.interfaces.cloudsharedfilesystem import (
    CloudSharedFilesystem
)
from ccai.provisioning.model.cloud.cloudstoragevolume import (
    CloudStorageVolume
)
from ccai.provisioning.model.cloud.cloudsubnet import CloudSubnet


class NebiusSpec:
    """
        Nebius-venue-scoped spec bundle.

        Holds lists of neutral resource objects in the natural dependency
        order.  The :class:`NebiusCloudProvisioner` walks this in
        ``validate / plan / apply``.

        ``parent_id`` is the Nebius project/folder identifier every resource
        is anchored to — the apex parent that identifies the venue instance.
    """

    def __init__(self, *, parent_id: str,
                 region_id: Optional[str] = None,
                 networks: Optional[List[CloudNetwork]] = None,
                 subnets: Optional[List[CloudSubnet]] = None,
                 security_groups: Optional[List[CloudSecurityGroup]] = None,
                 keypairs: Optional[List[CloudKeyPair]] = None,
                 instances: Optional[List[CloudInstance]] = None,
                 volumes: Optional[List[CloudStorageVolume]] = None,
                 buckets: Optional[List[CloudObjectBucket]] = None,
                 dns_records: Optional[List[CloudDnsRecord]] = None,
                 shared_filesystems: Optional[List[CloudSharedFilesystem]] = None,
                 load_balancers: Optional[List[CloudLoadBalancer]] = None,
                 infiniband_fabric: Optional[str] = None,
                 stop_vms_to_attach_filesystems: bool = False
                 ) -> None:
        """
            Construct a NebiusSpec.

            :param parent_id: The Nebius project/folder identifier.
            :param region_id: Optional default region identifier.
            :param networks: List of CloudNetwork.
            :param subnets: List of CloudSubnet.
            :param security_groups: List of CloudSecurityGroup.
            :param keypairs: List of CloudKeyPair.
            :param instances: List of CloudInstance.
            :param volumes: List of CloudStorageVolume.
            :param buckets: List of CloudObjectBucket.
            :param dns_records: List of CloudDnsRecord.
            :param shared_filesystems: List of CloudSharedFilesystem.
            :param load_balancers: List of CloudLoadBalancer.
            :param infiniband_fabric: Optional InfiniBand fabric for the GPU
                clusters this spec creates (``GpuClusterSpec.infiniband_fabric``,
                e.g. ``fabric-3``; see docs.nebius.com/compute/clusters/gpu).
                ``None`` sends no fabric and leaves the choice to Nebius.
            :param stop_vms_to_attach_filesystems: Opt in to stop an existing
                running VM, attach a shared filesystem it lacks and start it
                again (Nebius attaches filesystems only to stopped VMs).  Off
                by default: apply then refuses such a change, and plan shows
                it.  New VMs get their filesystems at creation and are never
                stopped.
        """
        self.parent_id: str = parent_id
        self.region_id: Optional[str] = region_id
        self.networks: List[CloudNetwork] = (
            list(networks) if networks is not None else []
        )
        self.subnets: List[CloudSubnet] = (
            list(subnets) if subnets is not None else []
        )
        self.security_groups: List[CloudSecurityGroup] = (
            list(security_groups) if security_groups is not None else []
        )
        self.keypairs: List[CloudKeyPair] = (
            list(keypairs) if keypairs is not None else []
        )
        self.instances: List[CloudInstance] = (
            list(instances) if instances is not None else []
        )
        self.volumes: List[CloudStorageVolume] = (
            list(volumes) if volumes is not None else []
        )
        self.buckets: List[CloudObjectBucket] = (
            list(buckets) if buckets is not None else []
        )
        self.dns_records: List[CloudDnsRecord] = (
            list(dns_records) if dns_records is not None else []
        )
        self.shared_filesystems: List[CloudSharedFilesystem] = (
            list(shared_filesystems) if shared_filesystems is not None else []
        )
        self.load_balancers: List[CloudLoadBalancer] = (
            list(load_balancers) if load_balancers is not None else []
        )
        self.infiniband_fabric: Optional[str] = infiniband_fabric
        self.stop_vms_to_attach_filesystems: bool = (
            stop_vms_to_attach_filesystems is True)
        return
