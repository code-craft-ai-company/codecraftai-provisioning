"""
    .. module:: dnsmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: DigitalOcean DNS record manager for the DigitalOcean venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.digitalocean.doclient import (
    DigitalOceanClient
)
from ccai.provisioning.venues.digitalocean.doerrors import (
    DoValidationError
)



from ccai.provisioning.venues.digitalocean.dopagination import (
    collect_all_pages
)
from ccai.provisioning.venues.destroysweep import DestroySweep

class DnsManager:
    """
        Manager for DigitalOcean DNS records.

        DigitalOcean DNS records hang off an existing domain; the domain
        must already exist on the account.  Records are matched by
        (name, type) within the domain so re-applying is idempotent.
    """

    KIND: str = "dns"

    def __init__(self, *, client: DigitalOceanClient) -> None:
        """
            Construct a DnsManager.

            :param client: DigitalOceanClient.
        """
        self._client: DigitalOceanClient = client
        return

    def _existing_record(self, *, zone: str, name: str,
                         record_type: str) -> Optional[Dict[str, Any]]:
        """
            Find an existing record matching (name, type) within the zone.

            :param zone: The DNS domain name.
            :param name: The record name.
            :param record_type: The DNS record type.

            :returns: The record dict, or None.
        """
        records = collect_all_pages(
            list_fn=self._client.domains.list_records,
            data_key="domain_records", domain_name=zone,
        )
        for record in records:
            if record.get("name", "") == name and record.get("type", "") == record_type:
                rtnval: Optional[Dict[str, Any]] = record
                return rtnval
        rtnval = None
        return rtnval

    def _matching_records(self, *, desired: CloudDnsRecord
                          ) -> List[Dict[str, Any]]:
        """
            Return the zone's records with the desired name and type whose
            data is one of the desired values (MYT-411): the records this
            run's record set consists of.

            :param desired: Desired CloudDnsRecord.

            :returns: The matching record dicts.
        """
        values = set(desired.values or [])
        records = collect_all_pages(
            list_fn=self._client.domains.list_records,
            data_key="domain_records", domain_name=desired.zone,
        )
        out: List[Dict[str, Any]] = []
        for record in records:
            if record.get("name", "") != desired.name:
                continue
            if record.get("type", "") != desired.record_type:
                continue
            if record.get("data", None) not in values:
                continue
            out.append(record)
        rtnval = out
        return rtnval

    def missing_values(self, *, desired: CloudDnsRecord) -> List[str]:
        """
            Return the desired values that have no record yet.

            :param desired: Desired CloudDnsRecord.

            :returns: The values still to create (spec order).
        """
        present = set(record.get("data", None)
                      for record in self._matching_records(desired=desired))
        rtnval = [value for value in (desired.values or [])
                  if value not in present]
        return rtnval

    def ensure(self, *, desired: CloudDnsRecord, run_id: str,
               aspects: Any = None) -> ProvisionedResource:
        """
            Create one record per value (MYT-411); values that already have
            a record are left as they are.

            :param desired: Desired CloudDnsRecord.
            :param run_id: Run identifier.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the record set.

            :raises: DoValidationError when the record has no value.
        """
        values = desired.values if desired.values is not None else []
        if len(values) == 0:
            err_msg_lines = ["DNS record requires at least one value."]
            err_msg_lines.append("RECORD: {}".format(desired.name))
            err_msg = os.linesep.join(err_msg_lines)
            raise DoValidationError(err_msg)

        for value in self.missing_values(desired=desired):
            body: Dict[str, Any] = {
                "type": desired.record_type,
                "name": desired.name,
                "data": value,
                "ttl": desired.ttl_seconds,
            }
            self._client.domains.create_record(
                domain_name=desired.zone, body=body
            )

        records = self._matching_records(desired=desired)
        rtnval = self._resource_for(desired=desired, records=records)
        return rtnval

    def _resource_for(self, *, desired: CloudDnsRecord,
                      records: List[Dict[str, Any]]) -> ProvisionedResource:
        """
            Build the ProvisionedResource of a record set.

            :param desired: Desired CloudDnsRecord.
            :param records: The record dicts of the set.

            :returns: A ProvisionedResource.
        """
        record_ids = [str(record.get("id", "")) for record in records]
        attributes: Dict[str, Any] = {}
        attributes["record_id"] = record_ids[0] if len(record_ids) > 0 \
            else ""
        attributes["record_ids"] = record_ids
        attributes["zone"] = desired.zone
        attributes["record_type"] = desired.record_type
        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name,
            venue_id=",".join(record_ids),
            attributes=attributes, tags={},
        )
        return rtnval

    def destroy_record(self, *, desired: CloudDnsRecord,
                       aspects: Any,
                       sweep: Optional[DestroySweep] = None) -> None:
        """
            Delete the records of the run's record set: name and type match
            and the data is one of the spec's values.  Other records with
            the same name (another value set by someone else) are kept
            (MYT-411).

            :param desired: Desired CloudDnsRecord.
            :param aspects: Aspects.
            :param sweep: Optional DestroySweep collecting failures.

            :returns: ``None``.
        """
        own_sweep = sweep is None
        if sweep is None:
            sweep = DestroySweep(venue_name="digitalocean")
        for record in self._matching_records(desired=desired):
            record_id = record.get("id", "")
            sweep.run(step="dns record {} {}".format(desired.name, record_id),
                      func=lambda rid=record_id:
                      self._client.domains.delete_record(
                          domain_name=desired.zone, domain_record_id=rid))
        if own_sweep is True:
            sweep.raise_if_failed()
        return

    def list_owned(self, *, dns_records: List[CloudDnsRecord]
                   ) -> List[ProvisionedResource]:
        """
            Return the run's DNS record sets that exist.

            :param dns_records: The spec's DNS records.

            :returns: List of ProvisionedResource entries.
        """
        out: List[ProvisionedResource] = []
        for desired in dns_records:
            records = self._matching_records(desired=desired)
            if len(records) == 0:
                continue
            out.append(self._resource_for(desired=desired, records=records))
        rtnval = out
        return rtnval
