"""
    .. module:: hypervcloudprovisioner
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: HypervCloudProvisioner — concrete CloudProvisioner for the
        Microsoft Hyper-V venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import os

from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional



from ccai.provisioning.venuedrivers import require_venue_driver

require_venue_driver(venue="hyperv", driver_module="ccai.interop.hyperv",
                     driver_distribution="codecraftai-interop-hyperv")

from ccai.interop.hyperv.aspectshyperv import DEFAULT_HYPERV_ASPECTS
from ccai.interop.hyperv.hypervclient import HypervClient

from ccai.provisioning.model.cloud.cloudprovisioner import CloudProvisioner
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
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

from ccai.provisioning.venues.hyperv.hvapplystages import HvApplyStages, host_name_part_problem
from ccai.provisioning.venues.hyperv.hvcloudinitrenderer import (
    HvCloudInitRenderer
)
from ccai.provisioning.venues.hyperv.hvdestroystages import (
    HvDestroyStages
)

from ccai.provisioning.venues.hyperv.hverrors import (
    ConfirmationRequiredError, HvValidationError
)
from ccai.provisioning.venues.hyperv.hvhostconfig import HvHostConfig
from ccai.provisioning.venues.hyperv.hvinventory import HvInventory
from ccai.provisioning.venues.hyperv.hvnotestranslator import (
    HvNotesTranslator
)
from ccai.provisioning.venues.hyperv.hvplanbuilder import HvPlanBuilder
from ccai.provisioning.venues.hyperv.hvresolver import HvResolver
from ccai.provisioning.venues.hyperv.hypervspec import HypervSpec
from ccai.provisioning.state.atomicwrite import write_tmp_then_rename
from ccai.provisioning.venues.runscope import require_runid
from ccai.provisioning.venues.venuevalidation import (
    preemption_policy_errors, vpn_join_errors
)
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkeys


#: File (inside the run's state-store directory) recording the switches and
#: data VHDX disks a run created (MYT-420, D42).
OWNERSHIP_FILE_NAME = "hyperv-ownership.json"



# Shared-FS kinds the Hyper-V venue does not realise.  VENUE_NATIVE means
# an SMB share mounted attach-only inside the guest.
_UNSUPPORTED_FS_KINDS = frozenset({
    "WEKA", "VAST", "GPFS", "BEEGFS", "EFS", "FILESTORE", "LUSTRE"
})

# Interconnect kinds that cannot be realised on Hyper-V at all.
_UNSUPPORTED_INTERCONNECT = frozenset({
    "INFINIBAND_HDR", "INFINIBAND_NDR", "INFINIBAND_XDR",
    "EFA", "GPUDIRECT_RDMA",
})


class HypervCloudProvisioner(CloudProvisioner):
    """
        Hyper-V-venue concrete :class:`CloudProvisioner` implementation.

        Microsoft Hyper-V offers no REST API; the venue drives the
        ``Hyper-V`` PowerShell module through the :class:`HypervClient`
        interop client.  The neutral resource model maps onto Hyper-V
        primitives as: ``CloudNetwork`` -> VMSwitch, ``CloudInstance`` -> VM
        (``New-VM`` plus a differencing boot VHDX), ``CloudStorageVolume``
        -> VHDX, ``CloudKeyPair`` -> cloud-init ssh keys, and
        ``VPNJoinSpec`` -> cloud-init delivered via an attached NoCloud ISO
        (Linux) or a ``SetupComplete.cmd`` unattend script (Windows).

        Hyper-V has no native object storage, load balancer, HPC
        interconnect or DNS surface; the corresponding neutral resources are
        rejected at ``validate`` time.  Tags and run-id ownership are
        encoded as a JSON envelope in the VM ``Notes`` field.
    """

    VENUE_NAME: str = "hyperv"

    def __init__(self, *, venue: CloudVenue, client: HypervClient,
                 host_config: HvHostConfig,
                 spec: Optional[HypervSpec] = None,
                 vpn_control_plane: Optional[Any] = None,
                 state_store: Optional[Any] = None) -> None:
        """
            Construct a HypervCloudProvisioner.

            :param venue: The CloudVenue this provisioner targets.
            :param client: The :class:`HypervClient` interop client.
            :param host_config: The HvHostConfig describing the host paths
                and the optional External-switch physical adapter.
            :param spec: Optional HypervSpec resource bundle.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl used
                by destroy to de-register VPN devices and by apply to mint
                auth keys.
            :param state_store: Optional ProvisioningStateStore.  Hyper-V
                switches and VHDX disks carry no ownership marker, so the
                ones a run creates are recorded in the run's state-store
                directory and read back by destroy / inventory from any
                process (MYT-420, D42).  Without a store the record lives
                only in this provisioner.
        """
        super().__init__(venue=venue, spec=spec)

        self._client: HypervClient = client
        self._host_config: HvHostConfig = host_config
        self._vpn_control_plane: Optional[Any] = vpn_control_plane
        self._state_store: Optional[Any] = state_store


        self._resolver: HvResolver = HvResolver(
            image_root=host_config.image_root)
        self._notes: HvNotesTranslator = HvNotesTranslator()
        self._cloud_init: HvCloudInitRenderer = HvCloudInitRenderer()

        self._plan_builder: HvPlanBuilder = HvPlanBuilder(
            client=client, host_config=host_config, resolver=self._resolver,
            notes=self._notes)
        self._apply_stages: HvApplyStages = HvApplyStages(
            client=client, host_config=host_config, resolver=self._resolver,
            notes=self._notes, cloud_init=self._cloud_init)
        self._destroy_stages: HvDestroyStages = HvDestroyStages(
            client=client, host_config=host_config, resolver=self._resolver,
            notes=self._notes)
        self._inventory: HvInventory = HvInventory(client=client,
                                                   notes=self._notes)

        self._last_run_id: Optional[str] = None
        self._last_vpn_records: List[Dict[str, Any]] = []
        self._last_created_networks: List[str] = []
        self._last_created_volumes: List[str] = []
        # D49: VMs whose cidata ISO an apply of this run wrote to the host.
        self._last_created_cidata: List[str] = []
        return

    # ------------------------------------------------------------------
    # Lifecycle: validate
    # ------------------------------------------------------------------

    def validate(self, *, aspects: Any = None) -> ValidationResult:
        """
            Validate the HypervSpec without any remote I/O.

            :param aspects: ProvisioningAspects (or compatible).

            :returns: A ValidationResult with ok=True on success.

            :raises: HvValidationError on any rejection.
        """
        spec = self._spec
        if spec is None:
            rtnval = ValidationResult(ok=True)
            return rtnval

        errors: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []

        for bucket in spec.buckets:
            errors.append({
                "resource": bucket.name,
                "error": ("Hyper-V has no native object storage; "
                          "CloudObjectBucket is unsupported."),
            })

        for lb in spec.load_balancers:
            errors.append({
                "resource": lb.name,
                "error": ("Hyper-V exposes no load balancer surface; "
                          "CloudLoadBalancer is unsupported."),
            })

        for dns in spec.dns_records:
            warnings.append({
                "resource": dns.name,
                "warning": ("Hyper-V has no DNS surface; CloudDnsRecord "
                            "must be realised externally."),
            })

        for sg in spec.security_groups:
            warnings.append({
                "resource": sg.name,
                "warning": ("Hyper-V has no native security-group surface; "
                            "CloudSecurityGroup is recorded in VM.Notes "
                            "only."),
            })

        for sfs in spec.shared_filesystems:
            if sfs.kind in _UNSUPPORTED_FS_KINDS:
                errors.append({
                    "resource": sfs.name,
                    "error": ("Hyper-V realises shared-FS only as an "
                              "attach-only SMB share; substitute "
                              "kind=VENUE_NATIVE for {}.").format(sfs.kind),
                })
            elif sfs.kind == "VENUE_NATIVE":
                if sfs.existing_id is None or len(sfs.existing_id) == 0:
                    errors.append({
                        "resource": sfs.name,
                        "error": ("Hyper-V shared-FS supports attach-only; "
                                  "set existing_id to an SMB share path."),
                    })

        for inst in spec.instances:
            self._validate_instance(instance=inst, errors=errors)

        # Instance and volume names become host file and folder names (the
        # boot and data VHDX, the VM folder, the cidata ISO): each must be a
        # plain file name part, so no path can leave its root directory.
        for kind, resources in (("VM", spec.instances), ("volume", spec.volumes)):
            for resource in resources:
                problem = host_name_part_problem(resource.name)
                if problem is not None:
                    errors.append({
                        "resource": str(resource.name),
                        "error": ("Hyper-V uses the {} name as a host file name, "
                                  "and {!r} is not a plain file name: {}.").format(
                                      kind, resource.name, problem),
                    })

        # MYT-082: the cidata ISO / SetupComplete.cmd reach the host through
        # host.write_file / vhdx.inject_file; a client without them
        # (older than interop-hyperv 1.4.0) is refused here.
        errors.extend(self._apply_stages.bootstrap_route_errors(spec=spec))

        errors.extend(preemption_policy_errors(
            provisioner=self, instances=spec.instances, venue_name="hyperv"))
        errors.extend(vpn_join_errors(instances=spec.instances,
                                      venue_name="hyperv"))

        # A vpn_join needs a control plane to mint its auth key (MYT-081).
        if self._vpn_control_plane is None:
            for inst in spec.instances:
                if inst.vpn_join is not None:
                    errors.append({
                        "resource": inst.name,
                        "error": ("vpn_join declared but no VPN control "
                                  "plane is configured to mint its auth "
                                  "key."),
                    })


        if len(errors) > 0:
            err_msg_lines = ["HypervCloudProvisioner.validate found errors."]
            for entry in errors:
                err_msg_lines.append("    {}: {}".format(
                    entry["resource"], entry["error"]))
            err_msg = os.linesep.join(err_msg_lines)
            raise HvValidationError(err_msg)

        rtnval = ValidationResult(ok=True, warnings=warnings)
        return rtnval

    def _validate_instance(self, *, instance: Any,
                           errors: List[Dict[str, Any]]) -> None:
        """
            Validate a single instance's image, size and interconnect.

            :param instance: The neutral CloudInstance.
            :param errors: The accumulating error list.

            :returns: ``None``.
        """
        try:
            self._resolver.image_to_parent_vhd(
                family=instance.image.family,
                version=instance.image.version,
                arch=instance.image.architecture)
        except HvValidationError as xcpt:
            errors.append({
                "resource": instance.name,
                "error": "Image not resolvable on Hyper-V: {}".format(xcpt),
            })

        try:
            self._resolver.size_to_hardware(size_hint=instance.size)
        except HvValidationError as xcpt:
            errors.append({
                "resource": instance.name,
                "error": "Size not resolvable on Hyper-V: {}".format(xcpt),
            })

        interconnect = instance.interconnect
        if interconnect is not None:
            if interconnect.kind in _UNSUPPORTED_INTERCONNECT:
                errors.append({
                    "resource": instance.name,
                    "error": ("Hyper-V cannot realise the requested HPC "
                              "interconnect {!r}.").format(interconnect.kind),
                })
        return

    # ------------------------------------------------------------------
    # Lifecycle: plan
    # ------------------------------------------------------------------

    def plan(self, *, aspects: Any = None) -> ProvisioningPlan:
        """
            Compute a CREATE / SKIP / UPDATE plan with read-only describes.

            :param aspects: ProvisioningAspects.

            :returns: A ProvisioningPlan.
        """
        run_id = self._run_id(aspects=aspects)
        runner = self._runner_aspects(aspects=aspects)
        rtnval = self._plan_builder.plan(spec=self._spec, run_id=run_id,
                                         aspects=runner)
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: apply
    # ------------------------------------------------------------------

    def apply(self, *, aspects: Any = None) -> ProvisioningResult:
        """
            Apply the spec idempotently.

            Stages: VMSwitch ensure -> parent VHD verification ->
            differencing boot VHDX -> ``New-VM`` -> processor / memory
            sizing -> data VHDX attach -> network adapter -> ``Set-VM``
            notes -> cloud-init ISO mount -> ``Start-VM``.

            :param aspects: ProvisioningAspects.

            :returns: A ProvisioningResult.

            :raises: ConfirmationRequiredError when a DELETE is planned
                without ``aspects.confirm=True``.
        """
        spec = self._spec
        if spec is None:
            rtnval = ProvisioningResult()
            return rtnval

        run_id = self._run_id(aspects=aspects)
        runner = self._runner_aspects(aspects=aspects)
        self._last_run_id = run_id

        plan = self._plan_builder.plan(spec=spec, run_id=run_id,
                                       aspects=runner)
        confirm = self._aspect_attr(aspects=aspects, name="confirm",
                                    default=False)
        for action in plan.actions:
            if action.intent == PlannedActionIntent.DELETE.value:
                if confirm is not True:
                    err_msg_lines = [
                        "HypervCloudProvisioner.apply has a planned DELETE."
                    ]
                    err_msg_lines.append(
                        "    {}: {}".format(action.resource_kind,
                                            action.resource_name))
                    err_msg_lines.append(
                        "Re-run with aspects.confirm=True to proceed.")
                    err_msg = os.linesep.join(err_msg_lines)
                    raise ConfirmationRequiredError(err_msg)

            update_instance = (
                action.intent == PlannedActionIntent.UPDATE.value
                and action.resource_kind == "instance")
            if update_instance is True and confirm is not True:
                err_msg_lines = [
                    "HypervCloudProvisioner.apply has a planned in-place "
                    "VM resize (UPDATE)."
                ]
                err_msg_lines.append(
                    "    {}: {}".format(action.resource_kind,
                                        action.resource_name))
                err_msg_lines.append(
                    "Set-VMProcessor / Set-VMMemory require the VM to be "
                    "stopped; re-run with aspects.confirm=True to proceed.")
                err_msg = os.linesep.join(err_msg_lines)
                raise ConfirmationRequiredError(err_msg)

        # MYT-417 (D42 P2): a same-named VM this run does not own is never
        # adopted; refuse before anything is created.
        self._apply_stages.require_owned_vms(spec=spec, run_id=run_id,
                                             aspects=runner)

        created: List[ProvisionedResource] = []
        updated: List[ProvisionedResource] = []
        skipped: List[str] = []
        vpn_records: List[Dict[str, Any]] = []
        vpn_authkeys = self._mint_authkeys(spec=spec, aspects=aspects)


        switch_state = self._apply_stages.apply_switches(
            spec=spec, run_id=run_id, created=created, skipped=skipped,
            aspects=runner)
        cidata_written: List[str] = []
        self._apply_stages.apply_vms(
            spec=spec, run_id=run_id, switch_state=switch_state,
            created=created, updated=updated, skipped=skipped,
            vpn_records=vpn_records, vpn_authkeys=vpn_authkeys,
            aspects=runner, cidata_written=cidata_written)

        self._last_vpn_records = vpn_records

        # Record what this run actually created (switches and data disks that
        # did not already exist) so destroy removes only those and never a
        # shared/pre-existing switch or disk.  A later apply of the same run
        # skips them, so the record accumulates (MYT-420) and is persisted
        # in the run's state-store directory for a destroy from another
        # process.
        for resource in created:
            if resource.kind == "network":
                if resource.name not in self._last_created_networks:
                    self._last_created_networks.append(resource.name)
            elif resource.kind == "volume":
                if resource.name not in self._last_created_volumes:
                    self._last_created_volumes.append(resource.name)
        # D49: the cidata ISOs written, so a destroy that finds the VM
        # already gone still deletes the ISO (it can hold the VPN key).
        for name in cidata_written:
            if name not in self._last_created_cidata:
                self._last_created_cidata.append(name)
        self._save_ownership(run_id=run_id)


        rtnval = ProvisioningResult(created=created, updated=updated,
                                    skipped=skipped, errors=[])
        return rtnval

    # ------------------------------------------------------------------
    # Lifecycle: destroy
    # ------------------------------------------------------------------

    def _destroy_impl(self, *, aspects: Any) -> None:
        """
            Destroy every run-id-owned resource in reverse apply order.

            :param aspects: ProvisioningAspects (confirm already gated).

            :returns: ``None``.
        """
        run_id = self._run_id(aspects=aspects)
        runner = self._runner_aspects(aspects=aspects)
        networks, volumes = self._owned_networks_and_volumes(run_id=run_id)
        cidata = self._owned_cidata(run_id=run_id)
        self._destroy_stages.destroy(
            spec=self._spec, run_id=run_id,
            vpn_records=self._last_vpn_records,
            vpn_control_plane=self._vpn_control_plane, aspects=runner,
            created_networks=networks, created_volumes=volumes,
            created_cidata=cidata)
        # The sweep raised if anything failed; forget the record only after
        # a clean teardown.
        self._last_created_networks = []
        self._last_created_volumes = []
        self._last_created_cidata = []
        self._save_ownership(run_id=run_id, clear=True)
        return

    # ------------------------------------------------------------------
    # Lifecycle: inventory
    # ------------------------------------------------------------------

    @classmethod
    def inventory_kinds(cls) -> Optional[FrozenSet[str]]:
        """
            The resource kinds ``inventory()`` enumerates (MYT-165).

            Hyper-V switches and VHDX disks carry no ownership marker, so
            inventory lists the run's VMs only; the engine's VERIFY does not
            look for the networks / volumes apply reports.

            :returns: ``frozenset({"instance"})``.
        """
        rtnval: Optional[FrozenSet[str]] = frozenset({"instance"})
        return rtnval

    def inventory(self, *, aspects: Any = None) -> List[ProvisionedResource]:
        """
            Enumerate run-id-owned VMs for the run.

            :param aspects: ProvisioningAspects.

            :returns: A list of ProvisionedResource entries.
        """
        run_id = self._run_id(aspects=aspects)
        runner = self._runner_aspects(aspects=aspects)
        rtnval = self._inventory.list_run(run_id=run_id, aspects=runner)
        return rtnval

    def persist_inventory(self, *, aspects: Any = None,
                          output_root: str = ".output") -> str:
        """
            Write the run inventory to a JSON file under the output root.

            :param aspects: ProvisioningAspects.
            :param output_root: The base output directory.

            :returns: The path of the written inventory file.
        """
        run_id = self._run_id(aspects=aspects)
        runner = self._runner_aspects(aspects=aspects)
        rtnval = self._inventory.persist(run_id=run_id, aspects=runner,
                                         output_root=output_root)
        return rtnval

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def record_vpn_device(self, *, instance_name: str,
                          device_id: str) -> None:
        """
            Record the VPN device id minted for an instance post-apply.

            :param instance_name: Neutral instance name.
            :param device_id: Provider-assigned device id.

            :returns: ``None``.
        """
        for record in self._last_vpn_records:
            if record.get("instance_name", "") == instance_name:
                record["vpn_device_id"] = device_id
                return
        self._last_vpn_records.append({"instance_name": instance_name,
                                       "vpn_device_id": device_id})
        return

    @property
    def last_vpn_records(self) -> List[Dict[str, Any]]:
        """
            Return the recorded VPN device records from the last apply.

            :returns: A defensive copy of the records.
        """
        rtnval = [dict(entry) for entry in self._last_vpn_records]
        return rtnval

    def _mint_authkeys(self, *, spec: Any,
                       aspects: Any) -> Dict[str, str]:
        """
            Mint VPN auth keys for every VPN-joined instance (MYT-081).

            :param spec: The HypervSpec.
            :param aspects: ProvisioningAspects.

            :returns: A map of instance name -> minted auth key.

            :raises: see :func:`mint_vpn_authkeys` (no placeholder fallback).
        """
        rtnval = mint_vpn_authkeys(instances=spec.instances,
                                   vpn_control_plane=self._vpn_control_plane,
                                   aspects=aspects)
        return rtnval

    def _ownership_path(self, *, run_id: str) -> Optional[Path]:
        """
            Return the ownership-record path in the run's state-store
            directory, or None when no state store is configured.

            :param run_id: The provisioning run identifier.

            :returns: The record Path or None.
        """
        if self._state_store is None:
            rtnval: Optional[Path] = None
            return rtnval
        rtnval = Path(self._state_store.run_dir(runid=run_id)) \
            / OWNERSHIP_FILE_NAME
        return rtnval

    def _owned_networks_and_volumes(self, *, run_id: str) -> Any:
        """
            Merge the in-memory ownership record with the persisted one.

            :param run_id: The provisioning run identifier.

            :returns: A (network names, volume names) tuple of lists.
        """
        networks = list(self._last_created_networks)
        volumes = list(self._last_created_volumes)
        path = self._ownership_path(run_id=run_id)
        if path is not None and path.exists():
            with open(str(path), "r", encoding="utf-8") as fh:
                document = json.load(fh)
            for name in document.get("networks", []):
                if name not in networks:
                    networks.append(name)
            for name in document.get("volumes", []):
                if name not in volumes:
                    volumes.append(name)
        rtnval = (networks, volumes)
        return rtnval

    def _owned_cidata(self, *, run_id: str) -> List[str]:
        """
            Merge the in-memory record of the VMs whose cidata ISO this run
            wrote with the persisted one (D49).  A record written before
            this field existed has no ``cidata`` key and contributes
            nothing.

            :param run_id: The provisioning run identifier.

            :returns: The VM names.
        """
        names = list(self._last_created_cidata)
        path = self._ownership_path(run_id=run_id)
        if path is not None and path.exists():
            with open(str(path), "r", encoding="utf-8") as fh:
                document = json.load(fh)
            for name in document.get("cidata", []):
                if isinstance(name, str) and name not in names:
                    names.append(name)
        rtnval = names
        return rtnval

    def _save_ownership(self, *, run_id: str, clear: bool = False) -> None:
        """
            Persist the switches / data disks this run owns (MYT-420) and
            the VMs whose cidata ISO it wrote (D49).

            :param run_id: The provisioning run identifier.
            :param clear: Write an empty record (after a clean destroy).

            :returns: ``None``.
        """
        path = self._ownership_path(run_id=run_id)
        if path is None:
            return
        networks: List[str] = []
        volumes: List[str] = []
        cidata: List[str] = []
        if clear is not True:
            networks, volumes = self._owned_networks_and_volumes(
                run_id=run_id)
            cidata = self._owned_cidata(run_id=run_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        document = {"run_id": run_id, "networks": sorted(networks),
                    "volumes": sorted(volumes), "cidata": sorted(cidata)}
        write_tmp_then_rename(path=path,
                              content=json.dumps(document, indent=2))
        return

    def _runner_aspects(self, *, aspects: Any) -> Any:
        """
            Resolve the AspectsRunner passed to interop client calls.

            :param aspects: ProvisioningAspects.

            :returns: An AspectsRunner instance.
        """
        candidate = self._aspect_attr(aspects=aspects, name="runner_aspects",
                                      default=None)
        if candidate is not None:
            rtnval = candidate
            return rtnval
        rtnval = DEFAULT_HYPERV_ASPECTS
        return rtnval

    def _run_id(self, *, aspects: Any) -> str:
        """
            Resolve the run identifier from aspects (D42 P6: required).

            :param aspects: ProvisioningAspects.

            :returns: A non-empty run id string.

            :raises: SchemaSemanticError when aspects.runid is unset.
        """
        rtnval = require_runid(aspects=aspects, venue_name=self._venue.name)
        return rtnval
