"""
    .. module:: linodereader
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LinodeReader — tag-filtered read-only lookups against the
               Linode REST client surface.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib

from typing import Any, Iterable, List, Optional

from ccai.provisioning.venues.runscope import run_scoped_name
from ccai.provisioning.venues.linode.linodetagtranslator import (
    RUN_ID_TAG_KEY, LinodeTagTranslator
)


#: Linode's tightest label limit (volumes and firewalls, MYT-596).
LINODE_LABEL_MAX = 32

#: Characters of the name hash kept when a long name must be truncated.
_NAME_HASH_LENGTH = 4


def _tags_of(*, obj: Any) -> List[str]:
    """
        Return the string-tag list of a Linode SDK object.

        :param obj: A Linode SDK object.

        :returns: A list of string tags (possibly empty).
    """
    tags = getattr(obj, "tags", None)
    if tags is None:
        rtnval: List[str] = []
        return rtnval
    rtnval = list(tags)
    return rtnval


class LinodeReader:
    """
        Read-only lookup helper for the Linode venue.

        Every ``find_*`` method enumerates the matching resource collection
        on the Linode REST client and matches ownership.  Instances,
        firewalls, and volumes carry the venue owner + run-id tags directly.
        VPCs carry the run-id marker in their ``description``.  SSH keys
        carry no tags, so they are matched by their exact run-scoped label.

        Labels are ``<name>-<token>`` where the token is a hash of the FULL
        run id, at most 32 characters (MYT-596/597).  Resources created
        before the rename are still found under their legacy label
        ``codecraftai-<run_id>-<name>``, matched exactly, never by prefix
        (D42 P1).
    """

    def __init__(self, *, client: Any, run_id: str,
                 translator: LinodeTagTranslator) -> None:
        """
            Construct a LinodeReader.

            :param client: A :class:`LinodeRestClient`-compatible object.
            :param run_id: The provisioning run identifier.
            :param translator: A LinodeTagTranslator.
        """
        self._client: Any = client
        self._run_id: str = run_id
        self._translator: LinodeTagTranslator = translator
        return

    def _owned_match(self, *, obj: Any, name: str) -> bool:
        """
            Test whether a Linode object is owned by the run and named.

            :param obj: A Linode SDK object.
            :param name: The neutral resource name to match.

            :returns: True when the object is owned and the name matches.
        """
        tags = _tags_of(obj=obj)
        owned = self._translator.is_owned_by_run(strings=tags,
                                                 run_id=self._run_id)
        if owned is not True:
            rtnval = False
            return rtnval
        resource_name = self._translator.resource_name_of(strings=tags)
        rtnval = resource_name == name
        return rtnval

    def _first_owned(self, *, collection: List[Any],
                     name: str) -> Optional[Any]:
        """
            Return the first owned object in a collection matching a name.

            :param collection: A list of Linode SDK objects.
            :param name: The neutral resource name.

            :returns: The matching object, or None.
        """
        for obj in collection:
            if self._owned_match(obj=obj, name=name):
                rtnval: Optional[Any] = obj
                return rtnval
        rtnval = None
        return rtnval

    def all_owned(self, *, collection: List[Any]) -> List[Any]:
        """
            Return every object in a collection owned by the run.

            :param collection: A list of Linode SDK objects.

            :returns: The owned subset.
        """
        out: List[Any] = []
        for obj in collection:
            tags = _tags_of(obj=obj)
            if self._translator.is_owned_by_run(strings=tags,
                                                run_id=self._run_id):
                out.append(obj)
        rtnval = out
        return rtnval

    @staticmethod
    def label_for_run(*, run_id: str, name: str) -> str:
        """
            Build the run-scoped Linode label of a resource.

            ``<name>-<token>`` with the token derived from the full run id;
            a name too long for 32 characters is truncated and suffixed with
            a short hash of the full name so two long names stay distinct.

            :param run_id: The run identifier.
            :param name: The neutral resource name.

            :returns: The label (at most 32 characters).
        """
        base = name
        room = LINODE_LABEL_MAX - 9
        if len(base) > room:
            digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
            base = "{}{}".format(
                name[:room - _NAME_HASH_LENGTH].rstrip("-_."),
                digest[:_NAME_HASH_LENGTH])
        rtnval = run_scoped_name(base=base, run_id=run_id,
                                 max_length=LINODE_LABEL_MAX)
        return rtnval

    def label_for(self, *, name: str) -> str:
        """
            Return this run's label for a resource name.

            :param name: The neutral resource name.

            :returns: The run-scoped label.
        """
        rtnval = self.label_for_run(run_id=self._run_id, name=name)
        return rtnval

    def legacy_label_for(self, *, name: str) -> str:
        """
            Return the pre-1.4 label of a resource name (D42 P1).

            :param name: The neutral resource name.

            :returns: ``codecraftai-<run_id>-<name>``.
        """
        rtnval = "codecraftai-{}-{}".format(self._run_id, name)
        return rtnval

    def vpc_marker(self) -> str:
        """
            Return the run-id marker apply writes into a VPC description.

            :returns: ``ccai:owner=<run_id>``.
        """
        rtnval = "{}={}".format(RUN_ID_TAG_KEY, self._run_id)
        return rtnval

    def owned_vpcs(self, *, names: Optional[Iterable[str]] = None
                   ) -> List[Any]:
        """
            Return every VPC owned by the run.

            A VPC is this run's when its description carries the run-id
            marker, or when its label is the exact (current or legacy) label
            of one of ``names``.  A label prefix is never enough: run ``ci``
            must not match run ``ci-2`` (MYT-597).

            :param names: Optional neutral network names from the spec.

            :returns: The list of owned VPC SDK objects.
        """
        labels = set()
        for name in (names or []):
            labels.add(self.label_for(name=name))
            labels.add(self.legacy_label_for(name=name))
        marker = self.vpc_marker()
        out: List[Any] = []
        for vpc in self._client.vpcs():
            if getattr(vpc, "description", None) == marker \
                    or getattr(vpc, "label", None) in labels:
                out.append(vpc)
        rtnval = out
        return rtnval

    def name_of_vpc(self, *, vpc: Any,
                    names: Optional[Iterable[str]] = None) -> str:
        """
            Recover the neutral network name of an owned VPC.

            :param vpc: An owned VPC SDK object.
            :param names: Optional neutral network names from the spec.

            :returns: The neutral name, or the VPC label when no spec name
                maps to it.
        """
        label = getattr(vpc, "label", "")
        for name in (names or []):
            if label in (self.label_for(name=name),
                         self.legacy_label_for(name=name)):
                rtnval = name
                return rtnval
        rtnval = str(label)
        return rtnval

    def find_vpc(self, *, name: str) -> Optional[Any]:
        """
            Find an owned VPC by name (current or legacy exact label).

            :param name: Neutral network name.

            :returns: The VPC SDK object, or None.
        """
        targets = (self.label_for(name=name), self.legacy_label_for(name=name))
        for vpc in self._client.vpcs():
            vpc_label = getattr(vpc, "label", None)
            if vpc_label in targets:
                rtnval: Optional[Any] = vpc
                return rtnval
        rtnval = None
        return rtnval

    def find_subnet(self, *, name: str,
                    network_names: Optional[Iterable[str]] = None
                    ) -> Optional[Any]:
        """
            Find an owned VPC subnet by name.

            The search is scoped to this run's owned VPCs so a subnet label
            (which is not run-scoped) cannot collide with another run's VPC.

            :param name: Neutral subnet name.
            :param network_names: Optional spec network names (legacy VPCs).

            :returns: The subnet SDK object, or None.
        """
        for vpc in self.owned_vpcs(names=network_names):
            subnets = getattr(vpc, "subnets", None)
            if subnets is None:
                continue
            for subnet in subnets:
                subnet_label = getattr(subnet, "label", None)
                if subnet_label == name:
                    rtnval: Optional[Any] = subnet
                    return rtnval
        rtnval = None
        return rtnval

    def find_firewall(self, *, name: str) -> Optional[Any]:
        """
            Find an owned Cloud Firewall by name.

            :param name: Neutral security-group name.

            :returns: The firewall SDK object, or None.
        """
        firewalls = list(self._client.networking.firewalls())
        rtnval = self._first_owned(collection=firewalls, name=name)
        return rtnval

    def find_sshkey(self, *, name: str) -> Optional[Any]:
        """
            Find an account SSH key by label.

            SSH keys do not carry tags; they are matched by their exact
            run-scoped (or legacy) label.

            :param name: Neutral keypair name.

            :returns: The SSH key SDK object, or None.
        """
        targets = (self.label_for(name=name), self.legacy_label_for(name=name))
        for key in self._client.profile.ssh_keys():
            key_label = getattr(key, "label", None)
            if key_label in targets:
                rtnval: Optional[Any] = key
                return rtnval
        rtnval = None
        return rtnval

    def find_instance(self, *, name: str) -> Optional[Any]:
        """
            Find an owned Linode instance by name.

            :param name: Neutral instance name.

            :returns: The instance SDK object, or None.
        """
        instances = list(self._client.linode.instances())
        rtnval = self._first_owned(collection=instances, name=name)
        return rtnval

    def find_volume(self, *, name: str) -> Optional[Any]:
        """
            Find an owned Block Storage volume by name.

            :param name: Neutral volume name.

            :returns: The volume SDK object, or None.
        """
        volumes = list(self._client.volumes())
        rtnval = self._first_owned(collection=volumes, name=name)
        return rtnval

    def find_bucket(self, *, name: str) -> Optional[Any]:
        """
            Find an Object Storage bucket by label.

            Buckets do not carry tags; they are matched by label.

            :param name: Neutral bucket name.

            :returns: The bucket SDK object, or None.
        """
        for bucket in self._client.object_storage.buckets():
            bucket_label = getattr(bucket, "label", None)
            if bucket_label is None:
                bucket_label = getattr(bucket, "id", None)
            if bucket_label == name:
                rtnval: Optional[Any] = bucket
                return rtnval
        rtnval = None
        return rtnval

    def find_domain(self, *, zone: str) -> Optional[Any]:
        """
            Find a DNS domain by its zone name.

            :param zone: The DNS zone name.

            :returns: The domain SDK object, or None.
        """
        for domain in self._client.domains():
            domain_name = getattr(domain, "domain", None)
            if domain_name == zone:
                rtnval: Optional[Any] = domain
                return rtnval
        rtnval = None
        return rtnval

    def find_dns_record(self, *, zone: str, name: str) -> Optional[Any]:
        """
            Find a DNS record within a zone by record name.

            :param zone: The DNS zone name.
            :param name: The record name.

            :returns: The record SDK object, or None.
        """
        records = self.find_dns_records(zone=zone, name=name)
        rtnval: Optional[Any] = records[0] if len(records) > 0 else None
        return rtnval

    def find_dns_records(self, *, zone: str, name: str,
                         record_type: Optional[str] = None) -> List[Any]:
        """
            Find every DNS record of a zone with a record name (and type).

            ``LinodeDomain.records`` is a method that lists the zone's
            records (MYT-087).

            :param zone: The DNS zone name.
            :param name: The record name.
            :param record_type: Optional record type filter.

            :returns: The matching record SDK objects (possibly empty).
        """
        out: List[Any] = []
        domain = self.find_domain(zone=zone)
        if domain is None:
            return out
        for record in domain.records():
            if getattr(record, "name", None) != name:
                continue
            if record_type is not None:
                live_type = getattr(record, "type", None)
                if live_type is None:
                    live_type = getattr(record, "record_type", None)
                if live_type is not None and live_type != record_type:
                    continue
            out.append(record)
        rtnval = out
        return rtnval

    @property
    def run_id(self) -> str:
        """
            Return the run identifier this reader is bound to.

            :returns: The run-id string.
        """
        rtnval = self._run_id
        return rtnval
