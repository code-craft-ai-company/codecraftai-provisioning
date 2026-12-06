"""
    .. module:: blockvolumemanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: OCI Block Volume manager for the Oracle Cloud venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []

from ccai.restclient.oracle import ocimodels

from ccai.restclient.oracle.ocierror import ServiceError
from ccai.restclient.oracle.ocipagination import (
    list_call_get_all_results
)


from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.cloudstoragevolume import (
    CloudStorageVolume
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.oracle.ocisessionfactory import (
    OciSessionFactory
)
from ccai.provisioning.venues.oracle.ociidempotency import (
    belongs_to_run, matches_resource, resource_name_of
)
from ccai.provisioning.venues.oracle.ocitagging import (
    base_resource_tags, from_freeform, to_freeform
)


# OCI Block Volume minimum size is 50 GB.
_MIN_VOLUME_GB = 50

# The HTTP status OCI answers an attach with when the volume is already
# attached -- to the requested instance or to any other.
_CONFLICT_STATUS = 409

# Volume attachment lifecycle states in which the attach is in place or
# underway.
_ATTACHED_STATES = ("ATTACHING", "ATTACHED")


def _is_attached_to(*, attachments: List[Any], instance_id: str,
                    volume_id: str) -> bool:
    """
        Report whether a volume is attached, or attaching, to an instance.

        :param attachments: ListVolumeAttachments entries.
        :param instance_id: OCI instance OCID.
        :param volume_id: OCI volume OCID.

        :returns: True when the volume is attached to the instance.
    """
    for attachment in attachments:
        if getattr(attachment, "instance_id", None) != instance_id:
            continue
        if getattr(attachment, "volume_id", None) != volume_id:
            continue
        if getattr(attachment, "lifecycle_state", None) in _ATTACHED_STATES:
            rtnval = True
            return rtnval

    rtnval = False
    return rtnval


class BlockVolumeManager:
    """
        Manager for OCI Block Volumes.

        Block volumes are created in an availability domain and attached to a
        compute instance after creation.  Idempotent ``ensure`` is done by
        freeform-tag lookup.
    """

    KIND: str = "volume"

    def __init__(self, *, session_factory: OciSessionFactory) -> None:
        """
            Construct a BlockVolumeManager.

            :param session_factory: OciSessionFactory.
        """
        self._session_factory: OciSessionFactory = session_factory
        return

    def _block(self) -> Any:
        """
            Return the OCI BlockstorageClient.

            :returns: An ``oci`` BlockstorageClient.
        """
        rtnval = self._session_factory.client(service_name="blockstorage")
        return rtnval

    def _compute(self) -> Any:
        """
            Return the OCI ComputeClient (used for volume attachment).

            :returns: An ``oci`` ComputeClient.
        """
        rtnval = self._session_factory.client(service_name="compute")
        return rtnval

    def find(self, *, run_id: str, name: str) -> Optional[Any]:
        """
            Find an existing owned volume by run+name freeform tags.

            :param run_id: Run identifier.
            :param name: Neutral volume name.

            :returns: An OCI Volume model object or None.
        """
        client = self._block()
        compartment_id = self._session_factory.region_config.compartment_id
        response = list_call_get_all_results(client.list_volumes, compartment_id=compartment_id)
        for volume in response.data:
            if matches_resource(entity=volume, run_id=run_id,
                                resource_name=name):
                rtnval: Optional[Any] = volume
                return rtnval
        rtnval = None
        return rtnval

    def ensure(self, *, desired: CloudStorageVolume, run_id: str,
               default_tags: List[Dict[str, str]],
               attach_instance_id: Optional[str],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a Block Volume.

            :param desired: Desired CloudStorageVolume.
            :param run_id: Run identifier.
            :param default_tags: Venue default tags.
            :param attach_instance_id: OCI instance OCID to attach to or None.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the volume.
            :raises: ServiceError when the attach fails, including the 409
                for a volume attached to a different instance.
        """

        client = self._block()
        compartment_id = self._session_factory.region_config.compartment_id
        availability_domain = (
            self._session_factory.region_config.availability_domain
        )
        existing = self.find(run_id=run_id, name=desired.name)

        if existing is None:
            neutral_tags = base_resource_tags(
                run_id=run_id, resource_name=desired.name,
                resource_kind=self.KIND, extra=dict(desired.tags),
                defaults=default_tags,
            )
            size_gb = desired.size_gb
            if size_gb < _MIN_VOLUME_GB:
                size_gb = _MIN_VOLUME_GB
            details = ocimodels.CreateVolumeDetails(
                compartment_id=compartment_id,
                availability_domain=availability_domain,
                size_in_gbs=size_gb,
                display_name="codecraftai-{}-{}".format(run_id, desired.name),
                freeform_tags=to_freeform(neutral_tags=neutral_tags),
            )
            created = client.create_volume(create_volume_details=details)
            existing = created.data

        volume_id = getattr(existing, "id", "")

        if attach_instance_id is not None and len(attach_instance_id) > 0:
            attach_details = ocimodels.AttachParavirtualizedVolumeDetails(
                type="paravirtualized",
                instance_id=attach_instance_id,
                volume_id=volume_id,
            )
            compute = self._compute()
            try:
                compute.attach_volume(attach_volume_details=attach_details)
            except ServiceError as xcpt:
                # A re-apply finds the volume already attached and OCI
                # answers 409.  OCI gives the same status when the volume is
                # attached to some other instance, so only an attachment of
                # this volume to the requested instance is tolerated.  Any
                # other error is real.
                if xcpt.status != _CONFLICT_STATUS:
                    raise
                listing = list_call_get_all_results(
                    compute.list_volume_attachments,
                    compartment_id=compartment_id,
                    instance_id=attach_instance_id, volume_id=volume_id,
                )
                already_attached = _is_attached_to(
                    attachments=listing.data, instance_id=attach_instance_id,
                    volume_id=volume_id,
                )
                if already_attached is False:
                    raise

        attributes: Dict[str, Any] = {}
        attributes["volume_id"] = volume_id
        attributes["size_gb"] = getattr(existing, "size_in_gbs",
                                        desired.size_gb)
        attributes["availability_domain"] = getattr(
            existing, "availability_domain", availability_domain
        )

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name, venue_id=volume_id,
            attributes=attributes,
            tags=from_freeform(
                freeform_tags=getattr(existing, "freeform_tags", None)
            ),
        )
        return rtnval

    def destroy(self, *, run_id: str, aspects: Any,
                failures: Optional[List[str]] = None) -> List[str]:
        """
            Destroy every owned Block Volume for the run.

            :param run_id: Run identifier.
            :param aspects: Aspects.
            :param failures: Optional list collecting one line per failed
                             delete; when omitted a failure is skipped as
                             before.

            :returns: List of destroyed volume OCIDs.
        """
        client = self._block()
        compartment_id = self._session_factory.region_config.compartment_id
        deleted: List[str] = []
        response = list_call_get_all_results(client.list_volumes, compartment_id=compartment_id)
        for volume in response.data:
            if not belongs_to_run(entity=volume, run_id=run_id):
                continue
            volume_id = getattr(volume, "id", "")
            try:
                client.delete_volume(volume_id=volume_id)
                deleted.append(volume_id)
            except Exception as delete_error:
                # Keep sweeping; the caller raises the collected
                # failures once every delete was attempted.
                if failures is not None:
                    failures.append("VOLUME {}: {}".format(
                        volume_id, delete_error))
        rtnval = deleted
        return rtnval

    def list_owned(self, *, run_id: str) -> List[ProvisionedResource]:
        """
            Return every owned Block Volume for the run.

            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._block()
        compartment_id = self._session_factory.region_config.compartment_id
        out: List[ProvisionedResource] = []
        response = list_call_get_all_results(client.list_volumes, compartment_id=compartment_id)
        for volume in response.data:
            if not belongs_to_run(entity=volume, run_id=run_id):
                continue
            name = resource_name_of(entity=volume)
            if name is None:
                continue
            attributes: Dict[str, Any] = {}
            attributes["volume_id"] = getattr(volume, "id", "")
            attributes["size_gb"] = getattr(volume, "size_in_gbs", 0)
            entry = ProvisionedResource(
                kind=self.KIND, name=name,
                venue_id=getattr(volume, "id", ""),
                attributes=attributes,
                tags=from_freeform(
                    freeform_tags=getattr(volume, "freeform_tags", None)
                ),
            )
            out.append(entry)
        rtnval = out
        return rtnval
