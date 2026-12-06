"""
    .. module:: azurecloudprovisioner
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: AzureCloudProvisioner — concrete CloudProvisioner for Azure.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import ipaddress
import os

from typing import Any, Dict, FrozenSet, List, Optional

from ccai.credentials.azuremanagedidentitycredential import (
    AzureManagedIdentityCredential
)
from ccai.credentials.azureserviceprincipalcredential import (
    AzureServicePrincipalCredential
)
from ccai.provisioning.model.cloud.cloudacceleratorcatalog import (
    CloudAcceleratorCatalog, default_accelerator_catalog
)
from ccai.provisioning.model.cloud.cloudprovisioner import CloudProvisioner
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.plannedaction import PlannedAction
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan
from ccai.provisioning.model.cloud.provisioningresult import (
    ProvisioningResult
)
from ccai.provisioning.model.cloud.validationresult import ValidationResult
from ccai.provisioning.model.cloud.acceleratornotofferederror import (
    AcceleratorNotOfferedOnVenueError
)
from ccai.provisioning.venues.vpncleanup import delete_vpn_device
from ccai.provisioning.cloudinit.bootstrapsecrets import (
    current_bootstrap_secrets
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.runscope import require_runid
from ccai.provisioning.venues.venuevalidation import (
    preemption_policy_errors, unsupported_feature_error, vpn_join_errors
)
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkey

from ccai.provisioning.venues.azure.azureerrors import (
    AzureValidationError
)
from ccai.provisioning.venues.azure.azureregionconfig import (
    AzureRegionConfig
)
from ccai.provisioning.venues.azure.azuresessionfactory import (
    AzureSessionFactory
)
from ccai.provisioning.venues.azure.azurespec import AzureSpec
from ccai.provisioning.venues.azure.azuretagging import (
    AZURE_TAG_KEY_MAX, AZURE_TAG_VALUE_MAX, from_azure
)
from ccai.provisioning.venues.azure.azuretask import resolve_poller
from ccai.provisioning.venues.azure.resources.blobmanager import (
    BlobManager
)
from ccai.provisioning.venues.azure.resources.diskmanager import (
    DiskManager
)
from ccai.provisioning.venues.azure.resources.dnsmanager import DnsManager
from ccai.provisioning.venues.azure.resources.imageresolver import (
    ImageResolver
)
from ccai.provisioning.venues.azure.resources.lustremanager import (
    LustreManager
)
from ccai.provisioning.venues.azure.resources.nicmanager import NicManager
from ccai.provisioning.venues.azure.resources.nsgmanager import (
    NsgManager, nsg_rule_errors
)
from ccai.provisioning.venues.azure.resources.placement import (
    PlacementManager
)
from ccai.provisioning.venues.azure.resources.resourcegroupmanager import (
    ResourceGroupManager
)
from ccai.provisioning.venues.azure.resources.subnetmanager import (
    SubnetManager
)
from ccai.provisioning.venues.azure.resources.vmmanager import (
    is_infiniband_sku, VmManager
)
from ccai.provisioning.venues.azure.resources.vnetmanager import (
    VnetManager
)


_UNSUPPORTED_FS_KINDS = frozenset({"WEKA", "VAST", "GPFS", "BEEGFS",
                                   "EFS", "FILESTORE", "VENUE_NATIVE"})

# Interconnect kinds the Azure venue refuses (EFA is AWS-only; OCI_RDMA is
# Oracle-only).  Azure exposes RDMA only through InfiniBand on NDv5 / NCv4.
_REJECTED_INTERCONNECTS = frozenset({"EFA", "OCI_RDMA"})

# The kinds inventory() enumerates (MYT-075); DNS records and attach-only
# shared filesystems are not owned resources.
_INVENTORY_KINDS = frozenset({"resource_group", "network", "subnet", "sg",
                              "nic", "public_ip", "placement_group",
                              "instance", "volume", "bucket"})

# Azure data-disk LUNs per VM (MYT-406).
_MAX_DATA_DISK_LUNS: int = 64

_INFINIBAND_INTERCONNECTS = frozenset({"INFINIBAND_HDR", "INFINIBAND_NDR",
                                       "INFINIBAND_XDR"})


def _all_tags_of(spec: AzureSpec) -> List[Dict[str, str]]:
    """
        Flatten every tag dict declared anywhere in an AzureSpec.

        :param spec: The AzureSpec.

        :returns: A list of single-entry tag dicts.
    """
    out: List[Dict[str, str]] = []
    for collection in (spec.networks, spec.subnets, spec.security_groups,
                       spec.instances, spec.volumes, spec.buckets):
        for entry in collection:
            tags = getattr(entry, "tags", None)
            if tags is not None:
                for tag in tags:
                    out.append(tag)
    rtnval = out
    return rtnval


class AzureCloudProvisioner(CloudProvisioner):
    """
        Azure-venue concrete :class:`CloudProvisioner` implementation.

        Composes the per-resource managers behind a five-verb lifecycle.
        The spec is an :class:`AzureSpec` bundle of neutral resource
        objects.  The Azure ResourceGroup is the apex container; it is
        created first on apply and removed last on destroy.
    """

    VENUE_NAME: str = "azure"

    def __init__(self, *, venue: CloudVenue,
                 credential: Any,
                 region_config: AzureRegionConfig,
                 spec: Optional[AzureSpec] = None,
                 session_factory: Optional[AzureSessionFactory] = None,
                 catalog: Optional[CloudAcceleratorCatalog] = None,
                 vpn_control_plane: Optional[Any] = None) -> None:
        """
            Construct an AzureCloudProvisioner.

            :param venue: CloudVenue.
            :param credential: AzureServicePrincipalCredential or
                               AzureManagedIdentityCredential.
            :param region_config: AzureRegionConfig.
            :param spec: Optional AzureSpec.
            :param session_factory: Optional AzureSessionFactory; supplied by
                                    tests with mock azure-mgmt clients.
            :param catalog: Optional accelerator catalog (defaults to the
                            packaged singleton).
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl;
                                      destroy uses this to de-register
                                      Tailscale / Twingate devices.
        """
        super().__init__(venue=venue, spec=spec)
        self._credential: Any = credential
        self._region_config: AzureRegionConfig = region_config

        if session_factory is not None:
            self._session_factory: AzureSessionFactory = session_factory
        else:
            self._session_factory = AzureSessionFactory(
                credential=credential, region_config=region_config
            )

        if catalog is not None:
            self._catalog: CloudAcceleratorCatalog = catalog
        else:
            self._catalog = default_accelerator_catalog()

        self._vpn_control_plane: Optional[Any] = vpn_control_plane

        self._rg_mgr: ResourceGroupManager = ResourceGroupManager(
            session_factory=self._session_factory
        )
        self._vnet_mgr: VnetManager = VnetManager(
            session_factory=self._session_factory
        )
        self._subnet_mgr: SubnetManager = SubnetManager(
            session_factory=self._session_factory
        )
        self._nsg_mgr: NsgManager = NsgManager(
            session_factory=self._session_factory
        )
        self._nic_mgr: NicManager = NicManager(
            session_factory=self._session_factory
        )
        self._image_resolver: ImageResolver = ImageResolver()
        self._placement_mgr: PlacementManager = PlacementManager(
            session_factory=self._session_factory
        )
        self._vm_mgr: VmManager = VmManager(
            session_factory=self._session_factory,
            image_resolver=self._image_resolver,
            placement_manager=self._placement_mgr,
            catalog=self._catalog,
        )
        self._disk_mgr: DiskManager = DiskManager(
            session_factory=self._session_factory
        )
        self._blob_mgr: BlobManager = BlobManager(
            session_factory=self._session_factory
        )
        self._dns_mgr: DnsManager = DnsManager(
            session_factory=self._session_factory
        )
        self._lustre_mgr: LustreManager = LustreManager(
            session_factory=self._session_factory
        )

        # Tracked across apply / destroy.
        self._last_run_id: Optional[str] = None
        self._last_vpn_records: List[Dict[str, Any]] = []
        self._generated_secrets: Dict[str, str] = {}
        return

    @classmethod
    def supports_preemption(cls) -> bool:
        """
            Azure offers Spot VMs, so this venue can preempt instances.

            :returns: True.
        """
        rtnval = True
        return rtnval

    @classmethod
    def inventory_kinds(cls) -> Optional[FrozenSet[str]]:
        """
            The resource kinds :meth:`inventory` enumerates (MYT-075).

            :returns: The kind set.
        """
        rtnval: Optional[FrozenSet[str]] = _INVENTORY_KINDS
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: validate
    # ------------------------------------------------------------------

    def validate(self, *, aspects: Any) -> ValidationResult:
        """
            Validate the AzureSpec without any azure-mgmt calls.

            :param aspects: ProvisioningAspects (or compatible).

            :returns: A ValidationResult with ok=True on success.
            :raises: AzureValidationError
        """
        is_sp = isinstance(self._credential, AzureServicePrincipalCredential)
        is_mi = isinstance(self._credential, AzureManagedIdentityCredential)
        if not is_sp and not is_mi:
            err_msg_lines = [
                "AzureCloudProvisioner requires an "
                "AzureServicePrincipalCredential or an "
                "AzureManagedIdentityCredential."
            ]
            err_msg_lines.append("ACTUAL: {}".format(
                type(self._credential).__name__
            ))
            err_msg = os.linesep.join(err_msg_lines)
            raise AzureValidationError(err_msg)

        # Every resource is anchored to a resolvable ResourceGroup name.
        resource_group = self._region_config.resource_group
        if resource_group is None or len(resource_group) == 0:
            raise AzureValidationError(
                "AzureCloudProvisioner.validate: every resource must be "
                "anchored to a ResourceGroup; region_config.resource_group "
                "is empty."
            )

        spec = self._spec
        if spec is None:
            rtnval = ValidationResult(ok=True)
            return rtnval

        errors: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []

        network_cidrs: Dict[str, str] = {}
        for net in spec.networks:
            network_cidrs[net.name] = net.cidr

        # Shared FS kind acceptance.
        for sfs in spec.shared_filesystems:
            if sfs.kind in _UNSUPPORTED_FS_KINDS:
                errors.append({
                    "resource": sfs.name,
                    "error": ("Azure realises shared-FS through Azure "
                              "Managed Lustre (kind=LUSTRE) or Azure NetApp "
                              "Files (kind=AZUREFILES).  Substitute for "
                              "{}.").format(sfs.kind),
                })
            elif sfs.kind in ("LUSTRE", "AZUREFILES"):
                if sfs.existing_id is None or len(sfs.existing_id) == 0:
                    errors.append({
                        "resource": sfs.name,
                        "error": ("Azure shared-FS v1 supports attach-only; "
                                  "set existing_id."),
                    })

        # Per-instance: interconnect + accelerator checks.
        for instance in spec.instances:
            if instance.interconnect is not None:
                ic_kind = instance.interconnect.kind
                if ic_kind in _REJECTED_INTERCONNECTS:
                    errors.append({
                        "resource": instance.name,
                        "error": ("Azure exposes RDMA only through "
                                  "InfiniBand on NDv5/NCv4 SKUs; got "
                                  "{}.").format(ic_kind),
                    })

            resolved_size: Optional[str] = None
            accelerators = instance.accelerators if instance.accelerators is not None else []
            if len(accelerators) > 0:
                first = accelerators[0]
                sku: Optional[str] = None
                try:
                    sku = self._catalog.resolve(
                        neutral_name=first.model, venue=self.VENUE_NAME
                    )
                # Only the venue-capability finding is aggregated here.  A
                # SchemaSemanticError from the catalog means the spec named an
                # accelerator that does not exist at all; that is information the
                # run cannot rely on, so it is deliberately NOT caught and halts.
                except AcceleratorNotOfferedOnVenueError as xcpt:
                    errors.append({
                        "resource": instance.name,
                        "error": "Accelerator not on Azure: {}".format(xcpt),
                    })

                if sku is not None:
                    resolved_size = sku
                    if instance.size is not None and len(instance.size) > 0:
                        if instance.size != sku and instance.size != first.model:
                            errors.append({
                                "resource": instance.name,
                                "error": ("Instance.size {!r} conflicts "
                                          "with resolved accelerator SKU "
                                          "{!r}.").format(
                                              instance.size, sku),
                            })

            if resolved_size is None:
                resolved_size = instance.size

            # InfiniBand interconnect requires an IB-capable Azure SKU.
            if instance.interconnect is not None:
                ic_kind = instance.interconnect.kind
                if ic_kind in _INFINIBAND_INTERCONNECTS:
                    if not is_infiniband_sku(vm_size=resolved_size):
                        errors.append({
                            "resource": instance.name,
                            "error": ("InfiniBand requested but the resolved "
                                      "VM size {!r} is not InfiniBand-"
                                      "capable; use an NDv5/NCv4 "
                                      "SKU.").format(resolved_size),
                        })
                    elif instance.placement_group is None or len(
                        instance.placement_group
                    ) == 0:
                        warnings.append({
                            "resource": instance.name,
                            "warning": ("InfiniBand SKU has no "
                                        "placement_group; a Proximity "
                                        "Placement Group will be created "
                                        "automatically."),
                        })

        # Features this venue cannot honour (D42 P4): REACQUIRE without a
        # reacquire hook (MYT-398), Twingate joins (MYT-076/588).
        errors.extend(preemption_policy_errors(
            provisioner=self, instances=spec.instances,
            venue_name=self.VENUE_NAME))
        errors.extend(vpn_join_errors(instances=spec.instances,
                                      venue_name=self.VENUE_NAME))

        # NSG rules the NSG model can express (MYT-226, MYT-276).
        for sg in spec.security_groups:
            errors.extend(nsg_rule_errors(security_group=sg))

        # One NSG per NIC (MYT-225): an instance names at most one group,
        # and it must exist.
        sg_names = {sg.name for sg in spec.security_groups}
        subnet_names = {subnet.name for subnet in spec.subnets}
        for instance in spec.instances:
            groups = list(instance.security_groups or [])
            if len(groups) > 1:
                errors.append(unsupported_feature_error(
                    resource=instance.name, venue_name=self.VENUE_NAME,
                    feature="More than one security group per instance",
                    hint="An Azure NIC takes exactly one NSG; merge the "
                         "rules into one group."))
            for group in groups:
                if group not in sg_names:
                    errors.append({
                        "resource": instance.name,
                        "error": ("Instance references unknown security "
                                  "group: {}.").format(group),
                    })
            if instance.subnet not in subnet_names:
                errors.append({
                    "resource": instance.name,
                    "error": ("Instance references unknown subnet: "
                              "{}.").format(instance.subnet),
                })

        # Volumes attach as data disks of a known instance (MYT-406).
        instance_names = {inst.name for inst in spec.instances}
        luns: Dict[str, int] = {}
        for vol in spec.volumes:
            if vol.attached_to is None or len(vol.attached_to) == 0:
                continue
            if vol.attached_to not in instance_names:
                errors.append({
                    "resource": vol.name,
                    "error": ("Volume references unknown instance: "
                              "{}.").format(vol.attached_to),
                })
                continue
            luns[vol.attached_to] = luns.get(vol.attached_to, 0) + 1
            if luns[vol.attached_to] > _MAX_DATA_DISK_LUNS:
                errors.append({
                    "resource": vol.name,
                    "error": ("More than {} data disks on instance "
                              "{}.").format(_MAX_DATA_DISK_LUNS,
                                            vol.attached_to),
                })

        # Tag length checks on every declared resource.
        for entry in _all_tags_of(spec=spec):
            for key, value in entry.items():
                if len(key) > AZURE_TAG_KEY_MAX:
                    errors.append({
                        "resource": "<tags>",
                        "error": "Tag key exceeds 512 chars: {!r}".format(
                            key
                        ),
                    })
                if len(value) > AZURE_TAG_VALUE_MAX:
                    errors.append({
                        "resource": "<tags>",
                        "error": "Tag value exceeds 256 chars: key={}.".format(
                            key
                        ),
                    })

        # Subnet containment.
        for subnet in spec.subnets:
            parent_cidr = network_cidrs.get(subnet.network, None)
            if parent_cidr is None:
                errors.append({
                    "resource": subnet.name,
                    "error": "Subnet references unknown network: {}.".format(
                        subnet.network
                    ),
                })
                continue
            try:
                parent_net = ipaddress.ip_network(parent_cidr, strict=False)
                child_net = ipaddress.ip_network(subnet.cidr, strict=False)
                if not child_net.subnet_of(parent_net):
                    errors.append({
                        "resource": subnet.name,
                        "error": ("Subnet CIDR {} is not contained in "
                                  "network CIDR {}.").format(
                                      subnet.cidr, parent_cidr),
                    })
            except (TypeError, ValueError) as xcpt:
                errors.append({
                    "resource": subnet.name,
                    "error": "Subnet/Network CIDR parse error: {}.".format(
                        xcpt
                    ),
                })

        if len(errors) > 0:
            err_msg_lines = ["AzureCloudProvisioner.validate found errors."]
            for entry in errors:
                err_msg_lines.append("    {}: {}".format(
                    entry["resource"], entry["error"]
                ))
            err_msg = os.linesep.join(err_msg_lines)
            raise AzureValidationError(err_msg)

        rtnval = ValidationResult(ok=True, warnings=warnings)
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: plan
    # ------------------------------------------------------------------

    def plan(self, *, aspects: Any) -> ProvisioningPlan:
        """
            Compute a CREATE/SKIP/UPDATE/DELETE plan.

            Performs read-only ``.get(...)`` calls; no mutation.

            :param aspects: ProvisioningAspects.

            :returns: A ProvisioningPlan.
        """
        run_id = self._run_id(aspects=aspects)
        resource_group = self._region_config.resource_group
        location = self._region_config.location
        spec = self._spec
        actions = []

        if spec is None:
            rtnval = ProvisioningPlan(actions=actions)
            return rtnval

        # ResourceGroup.
        rg_existing = self._rg_mgr.find(name=resource_group)
        if rg_existing is None:
            actions.append(self._planned_action_for(
                intent=PlannedActionIntent.CREATE,
                resource_kind="resource_group",
                resource_name=resource_group,
            ))
        elif self._rg_mgr.matches(existing=rg_existing, location=location):
            actions.append(self._planned_action_for(
                intent=PlannedActionIntent.SKIP,
                resource_kind="resource_group",
                resource_name=resource_group,
            ))
        else:
            actions.append(self._planned_action_for(
                intent=PlannedActionIntent.UPDATE,
                resource_kind="resource_group",
                resource_name=resource_group,
            ))

        # Networks.
        for net in spec.networks:
            existing = self._vnet_mgr.find(resource_group=resource_group,
                                           name=net.name)
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="network", resource_name=net.name,
                ))
            elif self._vnet_mgr.matches(existing=existing, desired=net):
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.SKIP,
                    resource_kind="network", resource_name=net.name,
                ))
            else:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.UPDATE,
                    resource_kind="network", resource_name=net.name,
                    diff={"after": {"cidr": net.cidr}},
                ))

        # Subnets.
        for subnet in spec.subnets:
            existing = self._subnet_mgr.find(
                resource_group=resource_group, vnet_name=subnet.network,
                name=subnet.name,
            )
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="subnet", resource_name=subnet.name,
                ))
            else:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.SKIP,
                    resource_kind="subnet", resource_name=subnet.name,
                ))

        # Security groups (NSG).
        for sg in spec.security_groups:
            existing = self._nsg_mgr.find(resource_group=resource_group,
                                          name=sg.name)
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="sg", resource_name=sg.name,
                ))
            elif self._nsg_mgr.matches(existing=existing, desired=sg):
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.SKIP,
                    resource_kind="sg", resource_name=sg.name,
                ))
            else:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.UPDATE,
                    resource_kind="sg", resource_name=sg.name,
                    diff={"note": "NSG rule drift detected."},
                ))

        # Instances (VM).  A VM size change across family is UPDATE-by-
        # recreate; Azure cannot resize across families with attached disks.
        for inst in spec.instances:
            existing = self._vm_mgr.find(resource_group=resource_group,
                                         name=inst.name)
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="instance", resource_name=inst.name,
                ))
            else:
                desired_size = self._vm_mgr.resolve_vm_size(instance=inst)
                hardware = getattr(existing, "hardware_profile", None)
                live_size = ""
                if hardware is not None:
                    live_size = getattr(hardware, "vm_size", "")
                if live_size != "" and live_size != desired_size:
                    actions.append(self._planned_action_for(
                        intent=PlannedActionIntent.UPDATE,
                        resource_kind="instance", resource_name=inst.name,
                        diff={"note": "VM size change is recreate-by-update.",
                              "before": {"vm_size": live_size},
                              "after": {"vm_size": desired_size}},
                    ))
                else:
                    actions.append(self._planned_action_for(
                        intent=PlannedActionIntent.SKIP,
                        resource_kind="instance", resource_name=inst.name,
                    ))

        # Volumes (managed disk).
        for vol in spec.volumes:
            existing = self._disk_mgr.find(resource_group=resource_group,
                                           name=vol.name)
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="volume", resource_name=vol.name,
                ))
            else:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.SKIP,
                    resource_kind="volume", resource_name=vol.name,
                ))

        # Buckets (blob).
        for bucket in spec.buckets:
            _account, existing = self._blob_mgr.resolve_account(
                resource_group=resource_group, run_id=run_id,
                name=bucket.name)
            if existing is None:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.CREATE,
                    resource_kind="bucket", resource_name=bucket.name,
                ))
            else:
                actions.append(self._planned_action_for(
                    intent=PlannedActionIntent.SKIP,
                    resource_kind="bucket", resource_name=bucket.name,
                ))

        # DNS records (no read-side check in v1; emit CREATE every plan).
        for record in spec.dns_records:
            actions.append(self._planned_action_for(
                intent=PlannedActionIntent.CREATE,
                resource_kind="dns", resource_name=record.name,
            ))

        # Load balancers are emit-skip until v1.5.
        for lb in spec.load_balancers:
            actions.append(self._planned_action_for(
                intent=PlannedActionIntent.SKIP,
                resource_kind="lb", resource_name=lb.name,
                diff={"note": "Azure Load Balancer apply is deferred to "
                              "v1.5."},
            ))

        # Owned-orphan scan: any resource still tagged ccai:owner=<run_id>
        # that no longer appears in the desired spec is an orphan and is
        # planned for DELETE.  Mirrors the AWS venue's approach so that drift
        # is surfaced up front.
        orphan_actions = self._plan_owned_orphans(
            run_id=run_id, resource_group=resource_group, spec=spec)
        for action in orphan_actions:
            actions.append(action)

        rtnval = ProvisioningPlan(actions=actions)
        return rtnval

    def _plan_owned_orphans(self, *, run_id: str, resource_group: str,
                            spec: AzureSpec) -> List[PlannedAction]:
        """
            Build DELETE actions for owner-tagged resources absent from spec.

            Enumerates the run's owned Azure resources through each per-kind
            manager's ``list_owned`` and emits a ``DELETE`` PlannedAction for
            every resource whose ``(kind, name)`` pair is not declared in the
            desired spec.

            :param run_id: The provisioning run identifier.
            :param resource_group: The Azure resource group name.
            :param spec: The desired AzureSpec.

            :returns: A list of DELETE PlannedAction entries.
        """
        desired_by_kind: Dict[str, set] = {
            "network": {net.name for net in spec.networks},
            "subnet": {subnet.name for subnet in spec.subnets},
            "sg": {sg.name for sg in spec.security_groups},
            "instance": {inst.name for inst in spec.instances},
            "volume": {vol.name for vol in spec.volumes},
            "bucket": {bucket.name for bucket in spec.buckets},
        }

        owned: List[ProvisionedResource] = []
        owned_vnets = self._vnet_mgr.list_owned(
            resource_group=resource_group, run_id=run_id)
        owned.extend(owned_vnets)
        for vnet_resource in owned_vnets:
            owned.extend(self._subnet_mgr.list_owned(
                resource_group=resource_group,
                vnet_name=vnet_resource.name))
        owned.extend(self._nsg_mgr.list_owned(
            resource_group=resource_group, run_id=run_id))
        owned.extend(self._vm_mgr.list_owned(
            resource_group=resource_group, run_id=run_id))
        owned.extend(self._disk_mgr.list_owned(
            resource_group=resource_group, run_id=run_id))
        owned.extend(self._blob_mgr.list_owned(
            resource_group=resource_group, run_id=run_id))

        out: List[PlannedAction] = []
        for resource in owned:
            declared = desired_by_kind.get(resource.kind, set())
            if resource.name in declared:
                continue
            out.append(self._planned_action_for(
                intent=PlannedActionIntent.DELETE,
                resource_kind=resource.kind, resource_name=resource.name,
                diff={"reason": ("Owner-tagged resource is absent from the "
                                 "desired spec."),
                      "venue_id": resource.venue_id},
            ))

        rtnval = out
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: apply
    # ------------------------------------------------------------------

    def apply(self, *, aspects: Any) -> ProvisioningResult:
        """
            Apply the spec idempotently.

            Stages: ResourceGroup → networking (vnet+subnet+nsg) → compute
            (nic+vm+disk) → storage (blob) → dns.

            :param aspects: ProvisioningAspects.

            :returns: A ProvisioningResult.
        """
        if self._spec is None:
            rtnval = ProvisioningResult()
            return rtnval

        run_id = self._run_id(aspects=aspects)
        self._last_run_id = run_id
        resource_group = self._region_config.resource_group
        location = self._region_config.location
        default_tags = self._region_config.default_tags

        created: List[ProvisionedResource] = []
        updated: List[ProvisionedResource] = []
        skipped: List[str] = []
        errors: List[Dict[str, Any]] = []
        vpn_records: List[Dict[str, Any]] = []

        spec = self._spec

        # --- ResourceGroup (apex container, created first) ---
        rg_existed = self._rg_mgr.find(name=resource_group) is not None
        rg_resource = self._rg_mgr.ensure(
            name=resource_group, location=location, run_id=run_id,
            default_tags=default_tags, aspects=aspects,
        )
        if rg_existed:
            skipped.append(resource_group)
        else:
            created.append(rg_resource)

        # --- networking ---
        vnet_state: Dict[str, ProvisionedResource] = {}
        for net in spec.networks:
            existed = self._vnet_mgr.find(resource_group=resource_group,
                                          name=net.name) is not None
            resource = self._vnet_mgr.ensure(
                desired=net, resource_group=resource_group,
                location=location, run_id=run_id,
                default_tags=default_tags, aspects=aspects,
            )
            vnet_state[net.name] = resource
            if existed:
                skipped.append(net.name)
            else:
                created.append(resource)

        nsg_state: Dict[str, ProvisionedResource] = {}
        for sg in spec.security_groups:
            existed = self._nsg_mgr.find(resource_group=resource_group,
                                         name=sg.name) is not None
            resource = self._nsg_mgr.ensure(
                desired=sg, resource_group=resource_group,
                location=location, run_id=run_id,
                default_tags=default_tags, aspects=aspects,
            )
            nsg_state[sg.name] = resource
            if existed:
                skipped.append(sg.name)
            else:
                created.append(resource)

        subnet_state: Dict[str, ProvisionedResource] = {}
        for subnet in spec.subnets:
            parent = vnet_state.get(subnet.network, None)
            if parent is None:
                # MYT-400: an unresolved reference is an error, not a skip.
                errors.append({
                    "resource": subnet.name,
                    "error": ("Subnet references unknown network {!r}; not "
                              "created.").format(subnet.network),
                })
                continue
            # MYT-225: NSGs are associated per NIC from the instance's own
            # security_groups, never "first NSG of the network" on the
            # subnet (that applied one group's rules to every instance).
            nsg_id: Optional[str] = None

            existed = self._subnet_mgr.find(
                resource_group=resource_group, vnet_name=subnet.network,
                name=subnet.name,
            ) is not None
            resource = self._subnet_mgr.ensure(
                desired=subnet, resource_group=resource_group,
                vnet_name=subnet.network, nsg_id=nsg_id, aspects=aspects,
            )
            subnet_state[subnet.name] = resource
            if existed:
                skipped.append(subnet.name)
            else:
                created.append(resource)

        # Key pairs carry no native Azure resource; the public key material
        # is injected into the VM admin SSH configuration.
        keypair_material: Dict[str, str] = {}
        for kp in spec.keypairs:
            keypair_material[kp.name] = kp.public_key_material

        # --- compute ---
        # Managed disks are created first so a new VM attaches its volumes
        # as data disks at create (MYT-406).
        disk_state: Dict[str, ProvisionedResource] = {}
        for vol in spec.volumes:
            if vol.attached_to is not None and \
                    vol.attached_to not in {i.name for i in spec.instances}:
                errors.append({
                    "resource": vol.name,
                    "error": ("Volume references unknown instance {!r}; not "
                              "created.").format(vol.attached_to),
                })
                continue
            existed = self._disk_mgr.find(resource_group=resource_group,
                                          name=vol.name) is not None
            resource = self._disk_mgr.ensure(
                desired=vol, resource_group=resource_group,
                location=location, run_id=run_id,
                default_tags=default_tags,
                attach_vm_name=vol.attached_to, aspects=aspects,
            )
            disk_state[vol.name] = resource
            if existed:
                skipped.append(vol.name)
            else:
                created.append(resource)

        vm_state: Dict[str, ProvisionedResource] = {}
        for index, inst in enumerate(spec.instances):
            subnet_res = subnet_state.get(inst.subnet, None)
            if subnet_res is None:
                errors.append({
                    "resource": inst.name,
                    "error": ("Instance references unresolved subnet {!r}; "
                              "not launched.").format(inst.subnet),
                })
                continue
            subnet_id = subnet_res.venue_id

            nic_nsg_id: Optional[str] = None
            for group in list(inst.security_groups or [])[:1]:
                nsg_res = nsg_state.get(group, None)
                if nsg_res is None:
                    errors.append({
                        "resource": inst.name,
                        "error": ("Instance references unresolved security "
                                  "group {!r}.").format(group),
                    })
                    continue
                nic_nsg_id = nsg_res.venue_id

            public_ip_id: Optional[str] = None
            if inst.public_ip is True:
                public_ip_id = self._ensure_public_ip(
                    instance_name=inst.name, resource_group=resource_group,
                    location=location, run_id=run_id,
                    default_tags=default_tags, aspects=aspects,
                )

            nic_existed = self._nic_mgr.find(
                resource_group=resource_group, instance_name=inst.name,
            ) is not None
            nic_resource = self._nic_mgr.ensure(
                instance_name=inst.name, resource_group=resource_group,
                location=location, subnet_id=subnet_id,
                public_ip_id=public_ip_id, run_id=run_id,
                default_tags=default_tags, aspects=aspects,
                nsg_id=nic_nsg_id,
            )
            if nic_existed:
                skipped.append(nic_resource.name)
            else:
                created.append(nic_resource)

            admin_public_key: Optional[str] = None
            if inst.keypair is not None:
                admin_public_key = keypair_material.get(inst.keypair, None)

            existing_vm = self._vm_mgr.find(resource_group=resource_group,
                                            name=inst.name)
            vm_existed = existing_vm is not None

            # MYT-076: one single-use key per new VPN-joined VM.
            authkey: Optional[str] = None
            if not vm_existed:
                authkey = mint_vpn_authkey(
                    instance=inst, vpn_control_plane=self._vpn_control_plane,
                    aspects=aspects)

            data_disks: List[Dict[str, Any]] = []
            for vol in spec.volumes:
                disk_res = disk_state.get(vol.name, None)
                if vol.attached_to != inst.name or disk_res is None:
                    continue
                data_disks.append({"name": vol.name, "id": disk_res.venue_id,
                                   "lun": len(data_disks)})

            resource, info = self._vm_mgr.ensure(
                desired=inst, resource_group=resource_group,
                location=location, run_id=run_id,
                nic_id=nic_resource.venue_id,
                admin_public_key=admin_public_key,
                default_tags=default_tags, authkey=authkey, aspects=aspects,
                index=index, data_disks=data_disks,
            )
            vm_state[inst.name] = resource

            # MYT-010: a generated admin password goes to the operator once
            # through the engine's bootstrap-secret channel (or this
            # provisioner when used directly); never into state.
            admin_password = info.pop("admin_password", None)
            if admin_password is not None:
                self._record_generated_secret(
                    key="{}/{}/admin_password".format(self._venue.name,
                                                      inst.name),
                    value=admin_password)

            # MYT-406: a volume added to an existing VM cannot be attached
            # yet (needs a VM update); report it instead of claiming it.
            if vm_existed and len(data_disks) > 0:
                attached_ids = {
                    str(getattr(getattr(disk, "managed_disk", None), "id", ""))
                    for disk in (getattr(getattr(existing_vm, "storage_profile",
                                                 None), "data_disks", None)
                                 or [])
                }
                for entry in data_disks:
                    if entry["id"] not in attached_ids:
                        errors.append({
                            "resource": entry["name"],
                            "error": ("Volume cannot be attached to the "
                                      "existing VM {!r}; re-create the VM "
                                      "to attach it.").format(inst.name),
                        })

            if vm_existed:
                skipped.append(inst.name)
            else:
                created.append(resource)
                if inst.vpn_join is not None:
                    vpn_records.append({
                        "instance_name": inst.name,
                        "vm_name": inst.name,
                        "vpn_provider": inst.vpn_join.provider,
                        "vpn_device_id": info.get("vpn_device_id", None),
                    })

        # Shared filesystems (attach-only): nothing is created, so the
        # attach is an update (MYT-075).
        for sfs in spec.shared_filesystems:
            resource = self._lustre_mgr.attach(desired=sfs, aspects=aspects)
            updated.append(resource)

        # --- storage ---
        for bucket in spec.buckets:
            _account, found = self._blob_mgr.resolve_account(
                resource_group=resource_group, run_id=run_id,
                name=bucket.name)
            existed = found is not None
            resource = self._blob_mgr.ensure(
                desired=bucket, resource_group=resource_group,
                location=location, run_id=run_id,
                default_tags=default_tags, aspects=aspects,
            )
            if existed:
                skipped.append(bucket.name)
            else:
                created.append(resource)

        # --- dns ---
        # Record-set PUT is an idempotent upsert, not inventoried: an
        # update (MYT-075).
        for record in spec.dns_records:
            resource = self._dns_mgr.ensure(
                desired=record, resource_group=resource_group,
                run_id=run_id, aspects=aspects,
            )
            updated.append(resource)

        self._last_vpn_records = vpn_records

        rtnval = ProvisioningResult(created=created, updated=updated,
                                    skipped=skipped, errors=errors)
        return rtnval

    def _ensure_public_ip(self, *, instance_name: str, resource_group: str,
                          location: str, run_id: str,
                          default_tags: List[Dict[str, str]],
                          aspects: Any) -> str:
        """
            Create or reuse a public IP address for a VM NIC.

            :param instance_name: Neutral instance name.
            :param resource_group: ResourceGroup name.
            :param location: Azure location.
            :param run_id: Run identifier.
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: The public IP resource id.
        """
        from ccai.provisioning.venues.azure.azureidempotency import (
            get_or_none
        )
        from ccai.provisioning.venues.azure.azuretagging import (
            azure_tags_for
        )

        client = self._session_factory.network_client()
        pip_name = "{}-pip".format(instance_name)
        existing = get_or_none(getter=client.public_ip_addresses.get,
                               resource_group_name=resource_group,
                               public_ip_address_name=pip_name)
        if existing is None:
            tags = azure_tags_for(run_id=run_id, resource_name=pip_name,
                                  resource_kind="public_ip",
                                  defaults=default_tags)
            params: Dict[str, Any] = {
                "location": location,
                "public_ip_allocation_method": "Static",
                "sku": {"name": "Standard"},
                "tags": tags,
            }
            poller = client.public_ip_addresses.begin_create_or_update(
                resource_group_name=resource_group,
                public_ip_address_name=pip_name, parameters=params,
            )
            existing = resolve_poller(
                poller=poller, aspects=aspects,
                description="create public ip {}".format(pip_name),
            )

        rtnval = getattr(existing, "id", pip_name)
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: destroy
    # ------------------------------------------------------------------

    def _destroy_impl(self, *, aspects: Any) -> None:
        """
            Destroy every owned resource in dependency order (MYT-157): VMs
            first, each delete poller resolved, then the NICs, public IPs,
            disks and networking they used, the resource group last.  Every
            step is attempted; failures are raised together (D42 P3).

            :param aspects: ProvisioningAspects.

            :raises: ProvisioningDestroyError when any step failed.
        """
        run_id = self._run_id(aspects=aspects)
        resource_group = self._region_config.resource_group
        sweep = DestroySweep(venue_name=self._venue.name)

        # 1. DNS records — undo upserts.
        if self._spec is not None:
            for record in self._spec.dns_records:
                sweep.run(step="dns record {}".format(record.name),
                          func=lambda record=record: self._dns_mgr.destroy_record(
                              desired=record, resource_group=resource_group,
                              aspects=aspects))

        # 2. VMs — capture vpn device records; pollers resolved.
        terminated = self._vm_mgr.destroy(resource_group=resource_group,
                                          run_id=run_id, aspects=aspects,
                                          sweep=sweep)

        # 3. VPN control-plane device cleanup.
        if self._vpn_control_plane is not None:
            device_ids: List[str] = []
            for record in list(self._last_vpn_records) + list(terminated):
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                if device_id not in device_ids:
                    device_ids.append(device_id)
            for device_id in device_ids:
                sweep.run(step="vpn device {}".format(device_id),
                          func=lambda device_id=device_id: delete_vpn_device(
                              vpn_control_plane=self._vpn_control_plane,
                              device_id=device_id, aspects=aspects))

        # 4. NICs.
        self._nic_mgr.destroy(resource_group=resource_group,
                              run_id=run_id, aspects=aspects, sweep=sweep)

        # 5. Public IPs (MYT-159).
        self._destroy_public_ips(resource_group=resource_group,
                                 run_id=run_id, aspects=aspects, sweep=sweep)

        # 6. Managed disks.
        self._disk_mgr.destroy(resource_group=resource_group,
                               run_id=run_id, aspects=aspects, sweep=sweep)

        # 7. Blob storage accounts.
        self._blob_mgr.destroy(resource_group=resource_group,
                               run_id=run_id, aspects=aspects, sweep=sweep)

        # 8. Proximity Placement Groups.
        self._placement_mgr.destroy(resource_group=resource_group,
                                    run_id=run_id, aspects=aspects,
                                    sweep=sweep)

        # 9. NSGs.
        self._nsg_mgr.destroy(resource_group=resource_group,
                              run_id=run_id, aspects=aspects, sweep=sweep)

        # 10. Subnets.
        if self._spec is not None:
            subnets_by_vnet: Dict[str, List[str]] = {}
            for subnet in self._spec.subnets:
                bucket = subnets_by_vnet.setdefault(subnet.network, [])
                bucket.append(subnet.name)
            for vnet_name, subnet_names in subnets_by_vnet.items():
                self._subnet_mgr.destroy(
                    resource_group=resource_group, vnet_name=vnet_name,
                    subnet_names=subnet_names, aspects=aspects, sweep=sweep,
                )

        # 11. VNets.
        self._vnet_mgr.destroy(resource_group=resource_group,
                               run_id=run_id, aspects=aspects, sweep=sweep)

        # 12. ResourceGroup — only when empty and owned by the run-id, and
        # only after every delete above has finished.
        if len(sweep.failures) == 0:
            sweep.run(step="resource group {}".format(resource_group),
                      func=lambda: self._rg_mgr.destroy(
                          name=resource_group, run_id=run_id,
                          aspects=aspects))

        sweep.raise_if_failed()
        return

    def _owned_public_ips(self, *, resource_group: str,
                          run_id: str) -> List[Any]:
        """
            The run's public IP addresses in the resource group.

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.

            :returns: The live public IP objects.
        """
        from ccai.provisioning.venues.azure.azureidempotency import (
            belongs_to_run
        )
        from ccai.restclient.azure.azurearmerror import ResourceNotFoundError

        client = self._session_factory.network_client()
        try:
            listing = list(client.public_ip_addresses.list(
                resource_group_name=resource_group))
        except ResourceNotFoundError:
            listing = []
        rtnval = [pip for pip in listing
                  if belongs_to_run(azure_tags=getattr(pip, "tags", None),
                                    run_id=run_id)]
        return rtnval

    def _destroy_public_ips(self, *, resource_group: str, run_id: str,
                            aspects: Any, sweep: DestroySweep) -> None:
        """
            Delete the run's public IP addresses (MYT-159).

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.
            :param aspects: Aspects (bound the delete pollers).
            :param sweep: The destroy sweep.
        """
        client = self._session_factory.network_client()
        for pip in self._owned_public_ips(resource_group=resource_group,
                                          run_id=run_id):
            pip_name = getattr(pip, "name", "")
            sweep.run(
                step="public_ip {}".format(pip_name),
                func=lambda pip_name=pip_name: resolve_poller(
                    poller=client.public_ip_addresses.begin_delete(
                        resource_group_name=resource_group,
                        public_ip_address_name=pip_name),
                    aspects=aspects,
                    description="delete public ip {}".format(pip_name)))
        return

    # ------------------------------------------------------------------
    # Lifecycle: inventory
    # ------------------------------------------------------------------

    def inventory(self, *, aspects: Any) -> List[ProvisionedResource]:
        """
            Enumerate owned resources for the run.

            :param aspects: ProvisioningAspects.

            :returns: A list of ProvisionedResource entries.
        """
        run_id = self._run_id(aspects=aspects)
        resource_group = self._region_config.resource_group
        out: List[ProvisionedResource] = []
        out.extend(self._rg_mgr.list_owned(name=resource_group,
                                           run_id=run_id))
        owned_vnets = self._vnet_mgr.list_owned(
            resource_group=resource_group, run_id=run_id)
        out.extend(owned_vnets)

        # Subnets carry no tags; enumerate them under each owned VNet.
        for vnet_resource in owned_vnets:
            out.extend(self._subnet_mgr.list_owned(
                resource_group=resource_group,
                vnet_name=vnet_resource.name))

        out.extend(self._nsg_mgr.list_owned(resource_group=resource_group,
                                            run_id=run_id))
        out.extend(self._nic_mgr.list_owned(resource_group=resource_group,
                                            run_id=run_id))
        for pip in self._owned_public_ips(resource_group=resource_group,
                                          run_id=run_id):
            out.append(ProvisionedResource(
                kind="public_ip", name=getattr(pip, "name", ""),
                venue_id=getattr(pip, "id", getattr(pip, "name", "")),
                attributes={"resource_group": resource_group},
                tags=from_azure(azure_tags=getattr(pip, "tags", None)),
            ))
        out.extend(self._placement_mgr.list_owned(
            resource_group=resource_group, run_id=run_id))
        out.extend(self._vm_mgr.list_owned(resource_group=resource_group,
                                           run_id=run_id))
        out.extend(self._disk_mgr.list_owned(resource_group=resource_group,
                                             run_id=run_id))
        out.extend(self._blob_mgr.list_owned(resource_group=resource_group,
                                             run_id=run_id))
        rtnval = out
        return rtnval

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def record_vpn_device(self, *, instance_name: str,
                          device_id: str) -> None:
        """
            Record the VPN device id minted for an instance.

            Allows the control-plane integration layer to register the
            device id post-apply so destroy can de-register it.

            :param instance_name: Neutral instance name.
            :param device_id: Provider-assigned device id.
        """
        for record in self._last_vpn_records:
            if record.get("instance_name", "") == instance_name:
                record["vpn_device_id"] = device_id
                return
        self._last_vpn_records.append({
            "instance_name": instance_name,
            "vpn_device_id": device_id,
        })
        return

    @property
    def last_vpn_records(self) -> List[Dict[str, Any]]:
        """
            Return the recorded VPN device records from the last apply.

            :returns: A defensive copy of the records.
        """
        rtnval = [dict(entry) for entry in self._last_vpn_records]
        return rtnval

    def _record_generated_secret(self, *, key: str, value: str) -> None:
        """
            Hand a generated secret to the operator (MYT-010): through the
            engine's bound bootstrap-secret container when present,
            otherwise kept here for :meth:`take_generated_secrets`.

            :param key: ``<venue>/<instance>/<purpose>``.
            :param value: The secret.
        """
        bound = current_bootstrap_secrets()
        if bound is not None:
            bound.record_generated_secret(key=key, value=value)
        else:
            self._generated_secrets[key] = value
        return

    def take_generated_secrets(self) -> Dict[str, str]:
        """
            Return the secrets generated by direct (engine-less) applies and
            forget them (delivered once).

            :returns: Map of key to secret.
        """
        rtnval = dict(self._generated_secrets)
        self._generated_secrets.clear()
        return rtnval

    def _run_id(self, *, aspects: Any) -> str:
        """
            Resolve the run identifier from aspects (D42 P6: the engine
            always seeds it; no venue-name fallback, MYT-589).

            :param aspects: ProvisioningAspects.

            :returns: A non-empty run id string.

            :raises: SchemaSemanticError when aspects carry no run id.
        """
        rtnval = require_runid(aspects=aspects, venue_name=self.VENUE_NAME)
        return rtnval
