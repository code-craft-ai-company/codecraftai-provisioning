"""
    .. module:: instancemanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: GCP Compute Engine instance manager — user-data, GPU SKU,
               compact placement, preemption.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional, Tuple

from ccai.provisioning.cloudinit.bootstraprenderer import (
    render_instance_user_data
)
from ccai.provisioning.model.cloud.cloudacceleratorcatalog import (
    CloudAcceleratorCatalog
)
from ccai.provisioning.model.cloud.cloudinstancesizecatalog import (
    CloudInstanceSizeCatalog
)
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.model.vpn.hostnametemplate import (
    render_instance_hostname
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.google.gcperrors import GcpValidationError
from ccai.provisioning.venues.google.gcpoperations import (
    labels_of, resource_or_none, wait_for_operation
)
from ccai.provisioning.venues.google.gcpsessionfactory import (
    GcpSessionFactory, SERVICE_COMPUTE
)
from ccai.provisioning.venues.google.gcpidempotency import (
    belongs_to_run
)
from ccai.provisioning.venues.google.gcptagging import (
    base_resource_labels, from_labels, owner_description, owner_resource_name
)


# Neutral image family → GCP image family resolution table.
_IMAGE_FAMILY_TABLE: Dict[str, Tuple[str, str]] = {
    "ubuntu": ("ubuntu-os-cloud", "ubuntu-{version}-lts"),
    "debian": ("debian-cloud", "debian-{version}"),
    "rhel": ("rhel-cloud", "rhel-{version}"),
    "windows-server": ("windows-cloud", "windows-{version}"),
}

# Machine families whose GPUs come with the machine type (MYT-080): an
# explicit guestAccelerators entry is wrong for them.
BUNDLED_GPU_FAMILIES = ("a2-", "a3-", "a4-", "g2-", "g4-")

# Neutral GPU model -> GCP acceleratorType for attachable-GPU families.
ATTACHABLE_GPU_TYPES: Dict[str, str] = {
    "T4": "nvidia-tesla-t4", "V100": "nvidia-tesla-v100",
    "P100": "nvidia-tesla-p100", "P4": "nvidia-tesla-p4",
    "L4": "nvidia-l4", "A100": "nvidia-tesla-a100",
}

# The guest user the instance's key pair is installed for (MYT-416).
SSH_USERNAME: str = "ccai"

# GCP machine families that support compact placement for A3 training.
_A3_FAMILY_MACHINE_TYPES = frozenset({
    "a3-highgpu-8g", "a3-megagpu-8g", "a3-ultragpu-8g",
})


def resolve_image_uri(*, image: CloudImage) -> str:
    """
        Resolve a neutral CloudImage to a GCP image-family resource URI.

        :param image: The neutral CloudImage.

        :returns: A ``projects/.../global/images/family/...`` URI.
        :raises: GcpValidationError
    """
    entry = _IMAGE_FAMILY_TABLE.get(image.family, None)
    if entry is None:
        err_msg_lines = ["Image family is not resolvable on GCP."]
        err_msg_lines.append("FAMILY: {!r}".format(image.family))
        err_msg_lines.append(
            "KNOWN: {}".format(", ".join(sorted(_IMAGE_FAMILY_TABLE.keys())))
        )
        err_msg = os.linesep.join(err_msg_lines)
        raise GcpValidationError(err_msg)

    project, family_template = entry
    version_token = image.version.replace(".", "")
    family = family_template.replace("{version}", version_token)
    rtnval = "projects/{}/global/images/family/{}".format(project, family)
    return rtnval


def is_a3_machine_type(*, machine_type: str) -> bool:
    """
        Return True when the machine type is an A3-family compact-capable SKU.

        :param machine_type: GCP machine type string.

        :returns: True when the machine type supports compact placement.
    """
    rtnval = machine_type in _A3_FAMILY_MACHINE_TYPES
    return rtnval


class InstanceManager:
    """
        Manager for GCP Compute Engine instances.

        Wires together:

        - cloud-init render into ``metadata.items["user-data"]``,
        - GPU SKU resolution via :class:`CloudAcceleratorCatalog`,
        - compact-placement ResourcePolicy attachment,
        - preemption-policy → spot / preemptible VMs,
        - label-based read-before-create for idempotence.
    """

    KIND: str = "instance"
    VENUE_NAME: str = "gcp"

    def __init__(self, *, session_factory: GcpSessionFactory,
                 catalog: CloudAcceleratorCatalog) -> None:
        """
            Construct an InstanceManager.

            :param session_factory: GcpSessionFactory.
            :param catalog: CloudAcceleratorCatalog (for GPU SKU lookup).
        """
        self._session_factory: GcpSessionFactory = session_factory
        self._catalog: CloudAcceleratorCatalog = catalog
        return

    def _client(self) -> Any:
        """
            Return the compute ``instances`` sub-client.

            :returns: The instances sub-client.
        """
        compute = self._session_factory.client(service_name=SERVICE_COMPUTE)
        rtnval = compute["instances"]
        return rtnval

    def _gcp_name(self, *, run_id: str, name: str) -> str:
        """
            Build the GCP-side instance name.

            :param run_id: Run identifier.
            :param name: Neutral instance name.

            :returns: A GCP-conformant instance name.
        """
        rtnval = "codecraftai-{}-{}".format(run_id, name).lower()
        return rtnval

    def resolve_machine_type(self, *, instance: CloudInstance) -> str:
        """
            Resolve the GCP machine type to launch.

            When ``accelerators`` is set with a GPU model, the catalog SKU is
            used; the user-supplied ``size`` must agree.  Otherwise ``size``
            is returned verbatim.

            :param instance: The neutral CloudInstance.

            :returns: GCP machine-type string.
            :raises: GcpValidationError
        """
        accelerators = (
            instance.accelerators if instance.accelerators is not None else []
        )
        gpu_accels = [a for a in accelerators if a.kind == "GPU"]
        if len(gpu_accels) == 0:
            size_catalog = CloudInstanceSizeCatalog.default()
            native = size_catalog.resolve(token=instance.size,
                                          venue=self.VENUE_NAME)
            effective = native if native is not None else instance.size
            rtnval = effective
            return rtnval

        first = gpu_accels[0]
        try:
            sku = self._catalog.resolve(neutral_name=first.model,
                                        venue=self.VENUE_NAME)
        except Exception as xcpt:
            err_msg_lines = [
                "GCP instance accelerator could not be resolved by the catalog."
            ]
            err_msg_lines.append("INSTANCE: {}".format(instance.name))
            err_msg_lines.append("MODEL: {}".format(first.model))
            err_msg_lines.append("CAUSE: {}".format(xcpt))
            err_msg = os.linesep.join(err_msg_lines)
            raise GcpValidationError(err_msg) from None

        if instance.size is not None and len(instance.size) > 0:
            if instance.size != sku and instance.size != first.model:
                err_msg_lines = [
                    "Instance.size conflicts with accelerator-resolved SKU."
                ]
                err_msg_lines.append("INSTANCE: {}".format(instance.name))
                err_msg_lines.append("REQUESTED_SIZE: {}".format(instance.size))
                err_msg_lines.append("RESOLVED_SKU: {}".format(sku))
                err_msg = os.linesep.join(err_msg_lines)
                raise GcpValidationError(err_msg)

        rtnval = sku
        return rtnval

    def render_user_data(self, *, instance: CloudInstance,
                         authkey: Optional[str],
                         run_id: Optional[str] = None,
                         index: int = 0) -> str:
        """
            Render the cloud-init body (yaml) for the instance.

            :param instance: The CloudInstance.
            :param authkey: Minted auth-key value.
            :param run_id: Run id for the ``{run_id}`` hostname token.
            :param index: Instance position for the ``{index}`` token.

            :returns: A yaml-formatted ``#cloud-config`` body, or "" when no
                      ``vpn_join`` is declared.

            :raises: SchemaSemanticError for an unknown hostname token.
        """
        rendered_hostname: Optional[str] = None
        if instance.vpn_join is not None:
            # MYT-768: shared renderer, unknown tokens fail.
            rendered_hostname = render_instance_hostname(
                instance=instance, index=index, run_id=run_id)

        # The shared composer folds VPN join, Python environments and the
        # raw user_data_script into one document.
        document = render_instance_user_data(
            instance=instance, authkey=authkey,
            rendered_hostname=rendered_hostname,
        )
        rtnval = document if document is not None else ""
        return rtnval

    def find(self, *, run_id: str, name: str,
             zone: str) -> Optional[Any]:
        """
            Find an existing owned instance by run+name labels.

            :param run_id: Run identifier.
            :param name: Neutral instance name.
            :param zone: Zone the instance lives in.

            :returns: An instance resource or None.
        """
        client = self._client()
        project = self._session_factory.project
        gcp_name = self._gcp_name(run_id=run_id, name=name)
        existing = resource_or_none(fetch=client.get, project=project,
                                    zone=zone, instance=gcp_name)
        if existing is None:
            rtnval: Optional[Any] = None
            return rtnval

        if not belongs_to_run(labels=labels_of(resource=existing),
                              run_id=run_id):
            rtnval = None
            return rtnval

        rtnval = existing
        return rtnval

    def ensure(self, *, desired: CloudInstance, run_id: str, zone: str,
               subnet_self_link: str, network_self_link: str,
               default_tags: List[Dict[str, str]],
               authkey: Optional[str],
               placement_policy_name: Optional[str],
               region: str,
               aspects: Any,
               index: int = 0,
               ssh_public_key: Optional[str] = None,
               network_tags: Optional[List[str]] = None,
               data_disk_links: Optional[List[Tuple[str, str]]] = None
               ) -> Tuple[ProvisionedResource, Dict[str, Any]]:
        """
            Match-then-act create-or-reuse for a Compute Engine instance.

            :param desired: Desired CloudInstance.
            :param run_id: Run identifier.
            :param zone: Zone to launch in.
            :param subnet_self_link: Resolved subnetwork self-link.
            :param network_self_link: Resolved VPC network self-link.
            :param default_tags: Venue default tags.
            :param authkey: Pre-minted VPN authkey (when vpn_join is set).
            :param placement_policy_name: Optional compact-placement policy.
            :param region: GCP region (for resource-policy reference).
            :param aspects: Aspects.
            :param index: Instance position (``{index}`` hostname token).
            :param ssh_public_key: The key pair's public key, installed as
                                   ``ssh-keys`` metadata (MYT-416).
            :param network_tags: Security-group network tags (MYT-225).
            :param data_disk_links: ``(volume name, disk self-link)`` pairs
                                    attached at create (MYT-406).

            :returns: (ProvisionedResource, info-dict).
        """
        client = self._client()
        project = self._session_factory.project
        gcp_name = self._gcp_name(run_id=run_id, name=desired.name)

        info: Dict[str, Any] = {}

        existing = self.find(run_id=run_id, name=desired.name, zone=zone)
        if existing is not None:
            attributes = self._instance_attributes(existing=existing,
                                                    zone=zone)
            resource = ProvisionedResource(
                kind=self.KIND, name=desired.name, venue_id=gcp_name,
                attributes=attributes,
                tags=from_labels(labels=labels_of(resource=existing)),
            )
            info["vpn_device_id"] = None
            rtnval = (resource, info)
            return rtnval

        machine_type = self.resolve_machine_type(instance=desired)
        image_uri = resolve_image_uri(image=desired.image)
        labels = base_resource_labels(
            run_id=run_id, resource_name=desired.name,
            resource_kind=self.KIND, extra=dict(desired.tags),
            defaults=default_tags,
        )

        user_data_body = self.render_user_data(
            instance=desired, authkey=authkey, run_id=run_id, index=index,
        )
        metadata_items: List[Dict[str, str]] = []
        if len(user_data_body) > 0:
            metadata_items.append({"key": "user-data",
                                   "value": user_data_body})
        if ssh_public_key is not None and len(ssh_public_key) > 0:
            metadata_items.append({
                "key": "ssh-keys",
                "value": "{}:{}".format(SSH_USERNAME, ssh_public_key.strip()),
            })

        # NEW-A3: request bodies use the Compute REST JSON field names.
        disks: List[Dict[str, Any]] = [{
            "boot": True,
            "autoDelete": True,
            "initializeParams": {"sourceImage": image_uri},
        }]
        for volume_name, disk_link in data_disk_links or []:
            disks.append({"boot": False, "autoDelete": False,
                          "source": disk_link, "deviceName": volume_name})

        body: Dict[str, Any] = {
            "name": gcp_name,
            "machineType": "zones/{}/machineTypes/{}".format(
                zone, machine_type
            ),
            "labels": labels,
            "description": owner_description(
                run_id=run_id, resource_name=desired.name,
                resource_kind=self.KIND, defaults=default_tags),
            "disks": disks,
            "networkInterfaces": [{
                "network": network_self_link,
                "subnetwork": subnet_self_link,
            }],
            "metadata": {"items": list(metadata_items)},
        }
        if network_tags:
            body["tags"] = {"items": list(network_tags)}

        if bool(desired.public_ip) is True:
            body["networkInterfaces"][0]["accessConfigs"] = [
                {"name": "External NAT", "type": "ONE_TO_ONE_NAT"}
            ]

        # GPU guest accelerators (MYT-080): bundled-GPU machine types carry
        # their GPUs; only attachable-GPU families get an explicit entry,
        # naming a real acceleratorType.
        accelerators = (
            desired.accelerators if desired.accelerators is not None else []
        )
        gpu_accels = [a for a in accelerators if a.kind == "GPU"]
        if len(gpu_accels) > 0 and \
                not machine_type.startswith(BUNDLED_GPU_FAMILIES):
            first = gpu_accels[0]
            accel_type = ATTACHABLE_GPU_TYPES.get(str(first.model).upper(),
                                                   None)
            if accel_type is None:
                err_msg_lines = ["GPU model has no GCP acceleratorType for "
                                 "an attachable-GPU machine type."]
                err_msg_lines.append("INSTANCE: {}".format(desired.name))
                err_msg_lines.append("MODEL: {}".format(first.model))
                err_msg_lines.append("MACHINE_TYPE: {}".format(machine_type))
                err_msg = os.linesep.join(err_msg_lines)
                raise GcpValidationError(err_msg)
            body["guestAccelerators"] = [{
                "acceleratorType": "zones/{}/acceleratorTypes/{}".format(
                    zone, accel_type
                ),
                "acceleratorCount": first.count,
            }]

        # Compact placement ResourcePolicy.
        if placement_policy_name is not None:
            policy_link = (
                "projects/{}/regions/{}/resourcePolicies/{}".format(
                    project, region, placement_policy_name
                )
            )
            body["resourcePolicies"] = [policy_link]

        # Preemption policy → spot / preemptible scheduling.
        policy = desired.preemption_policy
        if isinstance(policy, PreemptionPolicy):
            policy_value = policy.value
        else:
            policy_value = str(policy)

        if policy_value in ("REACQUIRE", "BEST_EFFORT"):
            body["scheduling"] = {
                "preemptible": True,
                "provisioningModel": "SPOT",
                "automaticRestart": False,
            }
        else:
            body["scheduling"] = {
                "preemptible": False,
                "provisioningModel": "STANDARD",
            }
        # MYT-080: GPU instances cannot live-migrate.
        if len(gpu_accels) > 0:
            body["scheduling"]["onHostMaintenance"] = "TERMINATE"

        operation = client.insert(project=project, zone=zone,
                                  instance_resource=body)
        wait_for_operation(operation=operation, aspects=aspects)
        created = client.get(project=project, zone=zone, instance=gcp_name)

        attributes = self._instance_attributes(existing=created, zone=zone)
        attributes["machine_type"] = machine_type
        attributes["image_uri"] = image_uri
        attributes["preemption_policy"] = policy_value
        if placement_policy_name is not None:
            attributes["placement_policy"] = placement_policy_name
        if len(user_data_body) > 0:
            attributes["user_data_present"] = True

        created_labels = labels_of(resource=created)
        if len(created_labels) == 0:
            created_labels = labels

        resource = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=gcp_name,
            attributes=attributes,
            tags=from_labels(labels=created_labels),
        )
        info["vpn_device_id"] = None
        info["user_data_body"] = user_data_body
        rtnval = (resource, info)
        return rtnval

    def _instance_attributes(self, *, existing: Any,
                             zone: str) -> Dict[str, Any]:
        """
            Build the attributes dict for a ProvisionedResource.

            :param existing: GCP instance resource.
            :param zone: Zone the instance lives in.

            :returns: Attributes dict.
        """
        out: Dict[str, Any] = {}
        instance_id = (
            str(existing.id) if existing.id != 0 else existing.name
        )
        out["instance_id"] = instance_id
        out["gcp_name"] = existing.name
        out["zone"] = zone
        out["status"] = existing.status

        private_ip = ""
        public_ip = ""
        for nic in existing.network_interfaces:
            if len(private_ip) == 0:
                private_ip = nic.network_i_p
            for access in nic.access_configs:
                if len(public_ip) == 0:
                    public_ip = access.nat_i_p
        out["private_ip"] = private_ip
        out["public_ip"] = public_ip
        rtnval = out
        return rtnval

    def destroy(self, *, run_id: str, zone: str,
                aspects: Any,
                sweep: Optional[DestroySweep] = None
                ) -> List[Dict[str, Any]]:
        """
            Delete every owned instance in the zone for the run, waiting on
            each delete operation (MYT-157) so disks and networking that
            follow are no longer in use.

            :param run_id: Run identifier.
            :param zone: Zone to scan.
            :param aspects: Aspects (bound the operation waits).
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of per-instance records.
        """
        client = self._client()
        project = self._session_factory.project
        records: List[Dict[str, Any]] = []
        local_sweep = sweep if sweep is not None else DestroySweep(
            venue_name="gcp")
        for entry in self.list_raw(run_id=run_id, zone=zone):
            gcp_name = entry.name
            if len(gcp_name) == 0:
                continue
            labels = labels_of(resource=entry)
            records.append({
                "instance_name": gcp_name,
                "vpn_device_id": labels.get("ccai_vpn-device-id", None),
            })
            local_sweep.run(
                step="{} {}".format(self.KIND, gcp_name),
                func=lambda gcp_name=gcp_name: wait_for_operation(
                    operation=client.delete(project=project, zone=zone,
                                            instance=gcp_name),
                    aspects=aspects))
        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = records
        return rtnval

    def list_raw(self, *, run_id: str,
                 zone: str) -> List[Any]:
        """
            Return raw owned instance resources for the run.

            :param run_id: Run identifier.
            :param zone: Zone to scan.

            :returns: List of instance resources.
        """
        client = self._client()
        project = self._session_factory.project
        out: List[Any] = []
        for entry in client.list(project=project, zone=zone):
            if belongs_to_run(labels=labels_of(resource=entry),
                              run_id=run_id):
                out.append(entry)
        rtnval = out
        return rtnval

    def list_owned(self, *, run_id: str,
                   zone: str) -> List[ProvisionedResource]:
        """
            Return every owned instance for the run as ProvisionedResources.

            :param run_id: Run identifier.
            :param zone: Zone to scan.

            :returns: List of ProvisionedResource entries.
        """
        out: List[ProvisionedResource] = []
        for entry in self.list_raw(run_id=run_id, zone=zone):
            labels = labels_of(resource=entry)
            name = owner_resource_name(
                description=getattr(entry, "description", None),
                labels=labels)
            if len(name) == 0:
                continue
            attributes = self._instance_attributes(existing=entry, zone=zone)
            resource = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=entry.name,
                attributes=attributes,
                tags=from_labels(labels=labels),
            )
            out.append(resource)
        rtnval = out
        return rtnval
