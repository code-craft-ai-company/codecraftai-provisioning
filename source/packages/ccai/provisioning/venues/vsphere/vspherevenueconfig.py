"""
    .. module:: vspherevenueconfig
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VSphereVenueConfig — placement + connection bundle for the
        VSphere venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Dict, List, Optional


class VSphereVenueConfig:
    """
        Bundle describing where a :class:`VSphereCloudProvisioner` operates.

        Holds the vCenter connection details, the default placement targets
        (datacenter / cluster / folder), the content-library scope used for
        image resolution, an NSX-presence flag, and a list of default tags
        applied to every resource the venue creates.
    """

    def __init__(self, *, host: str, datacenter: str, cluster: str,
                 folder: str, port: Optional[int] = None,
                 content_library_ids: Optional[List[str]] = None,
                 template_folder: Optional[str] = None,
                 nsx_available: bool = False,
                 subnet_vlan_ids: Optional[Dict[str, int]] = None,
                 default_tags: Optional[Dict[str, str]] = None,
                 subnet_port_groups: Optional[Dict[str, str]] = None,
                 verify_tls: bool = True) -> None:
        """
            Construct a VSphereVenueConfig.

            :param host: vCenter hostname or IP.
            :param datacenter: Datacenter name VMs are placed into.
            :param cluster: Cluster name VMs are placed into.
            :param folder: VM folder path for created VMs.
            :param port: Optional non-default vCenter port.
            :param content_library_ids: Optional content-library ids used as
                                        the image-resolution search scope.
            :param template_folder: Optional folder scanned for VM templates
                                    when no content-library item matches.
            :param nsx_available: True when NSX-T is present; gates
                                  CloudSecurityGroup / CloudLoadBalancer.
            :param subnet_vlan_ids: Deprecated and unused: the venue no
                                    longer creates distributed port groups
                                    (restclient-vsphere 1.3 removed the
                                    port-group API).  Accepted for
                                    compatibility.
            :param default_tags: Optional flat dict of tag key/value pairs
                                  applied to every created resource.
            :param subnet_port_groups: Optional mapping ``subnet_name ->
                                       port group name`` naming the
                                       pre-provisioned port group each
                                       CloudSubnet attaches to.  A subnet
                                       absent from the mapping uses a port
                                       group named like the subnet.
            :param verify_tls: Verify the vCenter TLS certificate (default
                               ``True``).  Set ``False`` only for a lab
                               vCenter with a self-signed certificate.

            :raises: ValueError
        """
        if host is None or len(host) == 0:
            raise ValueError("VSphereVenueConfig.host must not be empty.")
        if datacenter is None or len(datacenter) == 0:
            raise ValueError("VSphereVenueConfig.datacenter must not be empty.")
        if cluster is None or len(cluster) == 0:
            raise ValueError("VSphereVenueConfig.cluster must not be empty.")
        if folder is None or len(folder) == 0:
            raise ValueError("VSphereVenueConfig.folder must not be empty.")

        effective_library_ids = content_library_ids if content_library_ids is not None else []
        effective_vlan_ids = subnet_vlan_ids if subnet_vlan_ids is not None else {}
        effective_default_tags = default_tags if default_tags is not None else {}

        self._host: str = host
        self._datacenter: str = datacenter
        self._cluster: str = cluster
        self._folder: str = folder
        self._port: Optional[int] = port
        self._content_library_ids: List[str] = effective_library_ids
        self._template_folder: Optional[str] = template_folder
        self._nsx_available: bool = nsx_available
        self._subnet_vlan_ids: Dict[str, int] = effective_vlan_ids
        self._default_tags: Dict[str, str] = effective_default_tags
        self._subnet_port_groups: Dict[str, str] = dict(
            subnet_port_groups if subnet_port_groups is not None else {})
        self._verify_tls: bool = verify_tls
        return

    @property
    def host(self) -> str:
        """
            Return the vCenter host.

            :returns: The host string.
        """
        rtnval = self._host
        return rtnval

    @property
    def datacenter(self) -> str:
        """
            Return the placement datacenter name.

            :returns: The datacenter name.
        """
        rtnval = self._datacenter
        return rtnval

    @property
    def cluster(self) -> str:
        """
            Return the placement cluster name.

            :returns: The cluster name.
        """
        rtnval = self._cluster
        return rtnval

    @property
    def folder(self) -> str:
        """
            Return the VM folder path.

            :returns: The folder path.
        """
        rtnval = self._folder
        return rtnval

    @property
    def port(self) -> Optional[int]:
        """
            Return the optional vCenter port.

            :returns: The port number or None.
        """
        rtnval = self._port
        return rtnval

    @property
    def content_library_ids(self) -> List[str]:
        """
            Return the content-library search scope.

            :returns: A defensive copy of the library id list.
        """
        rtnval = list(self._content_library_ids)
        return rtnval

    @property
    def template_folder(self) -> Optional[str]:
        """
            Return the VM-template fallback folder.

            :returns: The folder path or None.
        """
        rtnval = self._template_folder
        return rtnval

    @property
    def nsx_available(self) -> bool:
        """
            Return whether NSX-T is present in this venue.

            :returns: True when NSX is available.
        """
        rtnval = self._nsx_available
        return rtnval

    @property
    def subnet_vlan_ids(self) -> Dict[str, int]:
        """
            Return the subnet-name to VLAN-id mapping.

            :returns: A defensive copy of the VLAN id mapping.
        """
        rtnval = dict(self._subnet_vlan_ids)
        return rtnval

    @property
    def subnet_port_groups(self) -> Dict[str, str]:
        """
            Return the subnet-name to pre-provisioned port-group mapping.

            :returns: A defensive copy of the mapping.
        """
        rtnval = dict(self._subnet_port_groups)
        return rtnval

    def port_group_for(self, *, subnet_name: str) -> str:
        """
            Return the pre-provisioned port group a subnet attaches to.

            :param subnet_name: The CloudSubnet name.

            :returns: The mapped port group name, or ``subnet_name`` when the
                subnet is not mapped.
        """
        rtnval = self._subnet_port_groups.get(subnet_name, subnet_name)
        return rtnval

    @property
    def verify_tls(self) -> bool:
        """
            Return whether the vCenter TLS certificate is verified.

            :returns: ``True`` unless the lab opt-out was chosen.
        """
        rtnval = self._verify_tls
        return rtnval

    @property
    def default_tags(self) -> Dict[str, str]:
        """
            Return the list of default tag dicts.

            :returns: A defensive copy of the default tag list.
        """
        rtnval = dict(self._default_tags)
        return rtnval
