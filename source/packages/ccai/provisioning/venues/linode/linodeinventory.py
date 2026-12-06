"""
    .. module:: linodeinventory
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LinodeInventory — enumerates run-id-tagged Linode resources as
               neutral ProvisionedResource records.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import os

from typing import Any, List, Optional

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.linode.linodereader import LinodeReader
from ccai.provisioning.venues.linode.linodespec import LinodeSpec
from ccai.provisioning.venues.linode.linodetagtranslator import (
    LinodeTagTranslator
)


class LinodeInventory:
    """
        Enumerator of owned Linode resources for a run.

        Walks the tag-filtered listings of firewalls, instances and volumes
        and the marker-matched VPCs (with their subnets), plus the untagged
        kinds the spec declares (SSH keys, buckets, DNS records), and emits
        :class:`ProvisionedResource` records under the names apply reports
        them by (MYT-165).
    """

    def __init__(self, *, client: Any, reader: LinodeReader,
                 translator: LinodeTagTranslator) -> None:
        """
            Construct a LinodeInventory.

            :param client: A :class:`LinodeRestClient`-compatible object.
            :param reader: A LinodeReader.
            :param translator: A LinodeTagTranslator.
        """
        self._client: Any = client
        self._reader: LinodeReader = reader
        self._translator: LinodeTagTranslator = translator
        return

    def _record_for(self, *, kind: str, obj: Any,
                    name: Optional[str] = None) -> ProvisionedResource:
        """
            Build a ProvisionedResource for an owned Linode object.

            :param kind: The neutral resource kind.
            :param obj: The Linode object.
            :param name: The neutral name, for untagged kinds.

            :returns: A ProvisionedResource.
        """
        tags = getattr(obj, "tags", None)
        tag_list = list(tags) if tags is not None else []
        effective_name = name
        if effective_name is None:
            effective_name = self._translator.resource_name_of(
                strings=tag_list) or ""
        venue_id = str(getattr(obj, "id", ""))
        rtnval = ProvisionedResource(
            kind=kind, name=effective_name, venue_id=venue_id,
            attributes={"venue_id": venue_id},
            tags=self._translator.from_linode(strings=tag_list),
        )
        return rtnval

    def list_run(self, *, aspects: Any,
                 spec: Optional[LinodeSpec] = None
                 ) -> List[ProvisionedResource]:
        """
            Enumerate owned resources for the run.

            :param aspects: Aspects.
            :param spec: The LinodeSpec, when known (untagged kinds and
                legacy-labelled VPCs are found through it).

            :returns: A list of ProvisionedResource entries.
        """
        out: List[ProvisionedResource] = []
        network_names = ([net.name for net in spec.networks]
                         if spec is not None else None)

        for vpc in self._reader.owned_vpcs(names=network_names):
            out.append(self._record_for(
                kind="network", obj=vpc,
                name=self._reader.name_of_vpc(vpc=vpc, names=network_names)))
            for subnet in (getattr(vpc, "subnets", None) or []):
                label = getattr(subnet, "label", None)
                if label:
                    out.append(self._record_for(kind="subnet", obj=subnet,
                                                name=label))

        for firewall in self._reader.all_owned(
                collection=list(self._client.networking.firewalls())):
            out.append(self._record_for(kind="sg", obj=firewall))

        for instance in self._reader.all_owned(
                collection=list(self._client.linode.instances())):
            out.append(self._record_for(kind="instance", obj=instance))

        for volume in self._reader.all_owned(
                collection=list(self._client.volumes())):
            out.append(self._record_for(kind="volume", obj=volume))

        if spec is not None:
            for kp in spec.keypairs:
                found = self._reader.find_sshkey(name=kp.name)
                if found is not None:
                    out.append(self._record_for(kind="keypair", obj=found,
                                                name=kp.name))
            for bucket in spec.buckets:
                found = self._reader.find_bucket(name=bucket.name)
                if found is not None:
                    out.append(self._record_for(kind="bucket", obj=found,
                                                name=bucket.name))
            for record in spec.dns_records:
                live = [entry for entry in self._reader.find_dns_records(
                            zone=record.zone, name=record.name,
                            record_type=record.record_type)
                        if getattr(entry, "target", None) in record.values]
                if len(live) > 0:
                    out.append(self._record_for(kind="dns", obj=live[0],
                                                name=record.name))

        rtnval = out
        return rtnval

    def persist(self, *, records: List[ProvisionedResource], run_id: str,
                output_root: str) -> str:
        """
            Persist the inventory under the provisioning output tree.

            Writes ``<output_root>/provisioning/<run_id>/
            linode-inventory.json``.

            :param records: The ProvisionedResource records to persist.
            :param run_id: The run identifier.
            :param output_root: The output root directory.

            :returns: The absolute path of the written file.
        """
        target_dir = os.path.join(output_root, "provisioning", run_id)
        os.makedirs(target_dir, exist_ok=True)
        target_path = os.path.join(target_dir, "linode-inventory.json")

        payload: List[Any] = []
        for record in records:
            payload.append({
                "kind": record.kind,
                "name": record.name,
                "venue_id": record.venue_id,
                "attributes": record.attributes,
                "tags": record.tags,
            })

        with open(target_path, "w", encoding="utf-8") as fileobj:
            json.dump(payload, fileobj, indent=4, sort_keys=True)

        rtnval = target_path
        return rtnval
