"""
    .. module:: lvinventory
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LvInventory — enumerates run-owned domains for the libvirt
               venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import os

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.libvirt.lvmetadatatranslator import (
    LvMetadataTranslator
)
from ccai.provisioning.venues.libvirt.lvnaming import (
    resource_name_for, spec_name_from
)


_INVENTORY_FILENAME = "libvirt-inventory.json"


class LvInventory:
    """
        Enumerates the libvirt domains, networks and data volumes owned by
        a provisioning run, each under its spec name (the name apply reports
        it by, MYT-085), with the venue-side name in ``attributes``.

        Domain ownership is decided by the ``codecraftai-run-id`` element
        in each domain's XML ``<metadata>`` block (never by name alone); the
        neutral tag list is recovered from the same block via
        :class:`LvMetadataTranslator`.  Networks and data volumes carry no
        metadata and are matched by their run-scoped venue names.
        IP discovery uses the QEMU guest agent when the interop client
        exposes it; otherwise the IP attribute is left empty.
    """

    def __init__(self, *, client: Any,
                 config: Any = None,
                 output_root: str = ".output",
                 metadata_translator: LvMetadataTranslator = None) -> None:
        """
            Construct an LvInventory.

            :param client: The libvirt interop client.
            :param config: The :class:`LibvirtVenueConfig` (unused
                today, retained for interface uniformity).
            :param output_root: The output root directory.
            :param metadata_translator: Optional
                :class:`LvMetadataTranslator`; defaults to a fresh
                instance.
        """
        self._client = client
        self._config = config
        self._output_root = output_root
        if metadata_translator is not None:
            self._metadata_translator: LvMetadataTranslator = (
                metadata_translator
            )
        else:
            self._metadata_translator = LvMetadataTranslator()
        return

    def list_run(self, *, run_id: str, aspects: Any,
                 spec: Optional[Any] = None,
                 legacy: bool = False) -> List[ProvisionedResource]:
        """
            Enumerate every run-owned domain, network and data volume.

            :param run_id: The provisioning run id.
            :param aspects: Behaviour control for the interop client.
            :param spec: The :class:`LibvirtSpec`, when known.
            :param legacy: Whether the run uses pre-1.4 names (D42 P1).

            :returns: A list of :class:`ProvisionedResource` records.
        """
        out: List[ProvisionedResource] = []

        instance_names = self._spec_names(
            entries=getattr(spec, "instances", None), run_id=run_id,
            legacy=legacy)
        for domain in self._client.domains.list_domains(aspects=aspects):
            domain_xml = self._client.domains.get_domain_xml(
                name=domain.name, aspects=aspects
            )
            embedded_run_id = self._metadata_translator.extract_run_id(
                domain_xml=domain_xml
            )
            if embedded_run_id != run_id:
                continue
            tags = self._metadata_translator.extract(
                domain_xml=domain_xml
            )
            ip_address = self._discover_ip(domain_name=domain.name,
                                           aspects=aspects)
            out.append(ProvisionedResource(
                kind="instance",
                name=self._neutral_name(venue_name=domain.name,
                                        by_venue=instance_names,
                                        run_id=run_id, legacy=legacy),
                venue_id=domain.uuid,
                attributes={"uuid": domain.uuid,
                            "venue_name": domain.name,
                            "state": domain.state,
                            "vcpus": domain.vcpus,
                            "memory_kib": domain.memory_kib,
                            "ip": ip_address},
                tags=tags,
            ))

        network_names = self._spec_names(
            entries=getattr(spec, "networks", None), run_id=run_id,
            legacy=legacy)
        for network in self._client.networks.list_networks(aspects=aspects):
            name = self._owned_name(venue_name=network.name,
                                    by_venue=network_names, spec=spec,
                                    run_id=run_id, legacy=legacy)
            if name is None:
                continue
            out.append(ProvisionedResource(
                kind="network", name=name,
                venue_id=getattr(network, "uuid", "") or network.name,
                attributes={"venue_name": network.name}))

        volume_names = self._spec_names(
            entries=getattr(spec, "volumes", None), run_id=run_id,
            legacy=legacy)
        pool_name = getattr(self._config, "boot_disk_pool", None)
        if pool_name and (spec is None or len(volume_names) > 0):
            for volume in self._client.volumes.list_volumes(
                    pool_name=pool_name, aspects=aspects):
                name = self._owned_name(venue_name=volume.name,
                                        by_venue=volume_names, spec=spec,
                                        run_id=run_id, legacy=legacy)
                if name is None:
                    continue
                out.append(ProvisionedResource(
                    kind="volume", name=name,
                    venue_id=getattr(volume, "path", "") or volume.name,
                    attributes={"venue_name": volume.name,
                                "pool": pool_name}))

        rtnval = out
        return rtnval

    @staticmethod
    def _spec_names(*, entries: Optional[List[Any]], run_id: str,
                    legacy: bool) -> Dict[str, str]:
        """
            Map the venue-side names of spec entries to their spec names.

            :param entries: Spec entries (instances, networks, volumes).
            :param run_id: The provisioning run id.
            :param legacy: Whether the run uses pre-1.4 names.

            :returns: venue name -> spec name.
        """
        rtnval: Dict[str, str] = {}
        for entry in (entries or []):
            rtnval[resource_name_for(spec_name=entry.name, run_id=run_id,
                                     legacy=legacy)] = entry.name
        return rtnval

    @staticmethod
    def _neutral_name(*, venue_name: str, by_venue: Dict[str, str],
                      run_id: str, legacy: bool) -> str:
        """
            Recover the spec name of an owned domain.

            :returns: The spec name, or the venue name when unmapped.
        """
        if venue_name in by_venue:
            rtnval = by_venue[venue_name]
            return rtnval
        recovered = spec_name_from(venue_name=venue_name, run_id=run_id,
                                   legacy=legacy)
        rtnval = recovered if recovered is not None else venue_name
        return rtnval

    @staticmethod
    def _owned_name(*, venue_name: str, by_venue: Dict[str, str],
                    spec: Optional[Any], run_id: str,
                    legacy: bool) -> Optional[str]:
        """
            Decide whether a metadata-less resource is the run's.

            With a spec only exact venue names count; without one, the
            run-token suffix of the current naming does (never the legacy
            8-character prefix).

            :returns: The spec name, or None when not the run's.
        """
        if spec is not None:
            rtnval: Optional[str] = by_venue.get(venue_name, None)
            return rtnval
        if legacy is True:
            rtnval = None
            return rtnval
        rtnval = spec_name_from(venue_name=venue_name, run_id=run_id)
        return rtnval

    def _discover_ip(self, *, domain_name: str, aspects: Any) -> str:
        """
            Discover a domain's primary IP via the QEMU guest agent.

            :param domain_name: The venue-side domain name.
            :param aspects: Behaviour control for the interop client.

            :returns: The discovered IP, or an empty string when the
                guest agent is unavailable.
        """
        agent_query = getattr(self._client.domains,
                              "guest_agent_addresses", None)
        if agent_query is None:
            rtnval = ""
            return rtnval

        try:
            addresses = agent_query(name=domain_name, aspects=aspects)
        except Exception:
            rtnval = ""
            return rtnval

        if addresses is not None and len(addresses) > 0:
            rtnval = str(addresses[0])
            return rtnval

        rtnval = ""
        return rtnval

    def persist(self, *, run_id: str,
                resources: List[ProvisionedResource]) -> str:
        """
            Persist an inventory snapshot to the run output directory.

            :param run_id: The provisioning run id.
            :param resources: The resources to persist.

            :returns: The path the inventory snapshot was written to.
        """
        directory = os.path.join(self._output_root, "provisioning", run_id)
        if not os.path.exists(directory):
            os.makedirs(directory, exist_ok=True)

        path = os.path.join(directory, _INVENTORY_FILENAME)
        document = []
        for resource in resources:
            document.append({
                "kind": resource.kind,
                "name": resource.name,
                "venue_id": resource.venue_id,
                "attributes": dict(resource.attributes),
                "tags": dict(resource.tags),
            })

        with open(path, "w", encoding="utf-8") as fh:
            json.dump(document, fh, indent=2, sort_keys=True)

        rtnval = path
        return rtnval
