"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               digitalocean venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re

from typing import Any, Dict, List

from ccai import testbase
from ccai.credentials.digitaloceanapitokencredential import (
    DigitalOceanApiTokenCredential
)
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.digitalocean.digitaloceancloudprovisioner import (
    DigitalOceanCloudProvisioner
)
from ccai.provisioning.venues.digitalocean.doclient import (
    DigitalOceanClient
)
from ccai.provisioning.venues.digitalocean.doerrors import (
    DoValidationError
)
from ccai.provisioning.venues.digitalocean.doregionconfig import (
    DoRegionConfig
)
from ccai.tests.provisioning.venues.digitalocean._mockclient import (
    MockDigitalOceanRawClient
)
from ccai.tests.provisioning.venues.digitalocean._specfactory import (
    basic_spec
)

from ccai.restclient.digitalocean.digitaloceanapierror import (
    SpacesRequestError
)

from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.provisioning.model.cloud.cloudobjectbucket import (
    CloudObjectBucket
)
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.venues.digitalocean.dotagtranslator import (
    base_resource_tags, decode_wire, encode_wire
)

from ccai.provisioning.venues.digitalocean.resources.dnsmanager import (
    DnsManager
)
from ccai.provisioning.venues.digitalocean.resources.firewallmanager import (
    FirewallManager
)
from ccai.provisioning.venues.digitalocean.resources.spacesmanager import (
    SpacesManager
)
from ccai.provisioning.venues.digitalocean.resources.sshkeymanager import (
    SshKeyManager
)


# DigitalOcean API reference, Tags model: name pattern ^[a-zA-Z0-9_\-\:]+$
_DO_TAG_PATTERN = re.compile(r"^[a-zA-Z0-9_\-:]+$")

_PUBLIC_KEY_A = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAA"
                 "AAAAAAAAAAAAAAAAAAAAAAAAA a@test")
_PUBLIC_KEY_B = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBB"
                 "BBBBBBBBBBBBBBBBBBBBBBBBB b@test")


class _Collection:
    """
        Minimal pydo-like collection backed by a list of dicts.
    """

    def __init__(self, *, key: str) -> None:
        self.key = key
        self.items: List[Dict[str, Any]] = []
        self.bodies: List[Dict[str, Any]] = []
        self.deleted: List[Any] = []
        return

    def list(self, **kwargs: Any) -> Dict[str, Any]:
        page = kwargs.get("page", 1)
        items = list(self.items) if page == 1 else []
        return {self.key: items}

    def list_records(self, **kwargs: Any) -> Dict[str, Any]:
        return self.list(**kwargs)

    def create(self, *, body: Dict[str, Any]) -> Dict[str, Any]:
        self.bodies.append(body)
        record = dict(body)
        record["id"] = len(self.bodies)
        self.items.append(record)
        return {self.key.rstrip("s"): record}

    def create_record(self, *, domain_name: str,
                      body: Dict[str, Any]) -> Dict[str, Any]:
        self.bodies.append(body)
        record = dict(body)
        record["id"] = 100 + len(self.bodies)
        self.items.append(record)
        return {"domain_record": record}

    def delete(self, **kwargs: Any) -> None:
        self.deleted.append(kwargs)
        return

    def delete_record(self, **kwargs: Any) -> None:
        self.deleted.append(kwargs)
        return


class _Spaces:
    def __init__(self, *, region: str, buckets: Dict[str, set]) -> None:
        self.region = region
        self._buckets = buckets
        return

    def head_bucket(self, *, Bucket: str) -> Dict[str, Any]:
        if Bucket not in self._buckets.setdefault(self.region, set()):
            raise SpacesRequestError("missing", status=404,
                                     code="NoSuchBucket")
        return {}

    def create_bucket(self, *, Bucket: str) -> Dict[str, Any]:
        self._buckets.setdefault(self.region, set()).add(Bucket)
        return {}

    def delete_bucket(self, *, Bucket: str) -> Dict[str, Any]:
        regional = self._buckets.setdefault(self.region, set())
        if Bucket not in regional:
            raise SpacesRequestError("missing in {}".format(self.region),
                                     status=404, code="NoSuchBucket")
        regional.discard(Bucket)
        return {}


class _FakeClient:
    def __init__(self) -> None:
        self.firewalls = _Collection(key="firewalls")
        self.ssh_keys = _Collection(key="ssh_keys")
        self.domains = _Collection(key="domain_records")
        self.buckets: Dict[str, set] = {}
        return

    def spaces(self, *, region: str) -> _Spaces:
        return _Spaces(region=region, buckets=self.buckets)


def test_myt161_tags_use_only_legal_do_characters():
    """
        MYT-161: the tags sent to DigitalOcean (owner, run, name, kind, user
        tags) use only DigitalOcean's tag charset; the ownership tag is
        'ccai-owner-<run id>' and decodes back.
    """
    neutral = base_resource_tags(run_id="2026-12-05.nightly/run 1",
                                 resource_name="web-1",
                                 resource_kind="instance",
                                 extra={"team": "ml"},
                                 defaults={"ccai:component": "test"})
    tags = encode_wire(neutral_tags=neutral)
    illegal = [tag for tag in tags if _DO_TAG_PATTERN.match(tag) is None]
    assert illegal == [], illegal
    owner = [tag for tag in tags if tag.startswith("ccai-owner-")]
    assert len(owner) == 1
    assert "team:ml" in tags
    decoded = decode_wire(do_tags=tags)
    assert decoded["team"] == "ml"
    assert decoded["ccai:component"] == "test"
    return


def test_myt591_no_egress_declared_keeps_outbound_open():
    """
        MYT-591: a group with no egress rules is sent outbound_rules=[]; a DO
        cloud firewall then denies all outbound traffic.
    """
    client = _FakeClient()
    manager = FirewallManager(client=client)
    sg = CloudSecurityGroup(
        name="web", network="vpc-a",
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=22,
                                        to_port=22,
                                        source_cidrs=["0.0.0.0/0"])])
    try:
        manager.ensure(desired=sg, run_id="r1", default_tags={},
                       droplet_ids=[], aspects=None)
    except Exception:
        pass
    assert len(client.firewalls.bodies) == 1
    assert len(client.firewalls.bodies[0]["outbound_rules"]) > 0, \
        "outbound_rules is empty: all egress blocked"
    return


def test_myt410_bucket_destroyed_in_the_region_it_was_created():
    """
        MYT-410: the bucket is created in bucket.region but destroyed through
        region_config.spaces_region, so it is leaked.
    """
    client = _FakeClient()
    manager = SpacesManager(client=client)
    bucket = CloudObjectBucket(name="data", region="fra1")
    manager.ensure(desired=bucket, run_id="r1", region="nyc3",
                   default_tags={}, aspects=None)
    # The provisioner passes each bucket's own region (MYT-410, D42), with
    # region_config.spaces_region only as the fallback.
    manager.destroy(run_id="r1", names=["data"], region="nyc3",
                    aspects=None, regions={"data": "fra1"})
    left = sorted(b for region in client.buckets.values() for b in region)
    assert left == [], "bucket leaked: {}".format(client.buckets)
    return


def test_myt411_every_dns_value_is_created():
    """
        MYT-411: only values[0] of a multi-value record set is created.
    """
    client = _FakeClient()
    manager = DnsManager(client=client)
    record = CloudDnsRecord(zone="example.com", name="app", record_type="A",
                            values=["1.1.1.1", "2.2.2.2"], ttl_seconds=300)
    manager.ensure(desired=record, run_id="r1", aspects=None)
    data = sorted(body["data"] for body in client.domains.bodies)
    assert data == ["1.1.1.1", "2.2.2.2"], data
    return


def test_myt411_destroy_keeps_preexisting_record():
    """
        MYT-411: a record that existed before the run (and that the run
        adopted as 'skipped') is deleted on destroy.
    """
    client = _FakeClient()
    client.domains.items.append({"id": 9, "name": "app", "type": "A",
                                 "data": "9.9.9.9", "ttl": 60})
    manager = DnsManager(client=client)
    record = CloudDnsRecord(zone="example.com", name="app", record_type="A",
                            values=["1.1.1.1"], ttl_seconds=300)
    manager.ensure(desired=record, run_id="r1", aspects=None)
    manager.destroy_record(desired=record, aspects=None)
    deleted_ids = [entry.get("domain_record_id") for entry in client.domains.deleted]
    assert 9 not in deleted_ids, "pre-existing record 9 deleted"
    return


def test_myt412_same_named_key_with_other_material_is_not_adopted():
    """
        MYT-412: find() adopts an account key named 'codecraftai-ops' even
        though its public key differs from the spec's.
    """
    client = _FakeClient()
    client.ssh_keys.items.append({"id": 99, "name": "codecraftai-ops",
                                  "fingerprint": "00:11", "public_key":
                                  _PUBLIC_KEY_B})
    manager = SshKeyManager(client=client)
    resource = manager.ensure(
        desired=CloudKeyPair(name="ops", public_key_material=_PUBLIC_KEY_A),
        run_id="r1", aspects=None)
    assert resource.venue_id != "99", \
        "foreign key with other material adopted"
    return


def test_myt412_destroy_spares_other_runs_key():
    """
        MYT-412: destroying run r1 deletes the 'codecraftai-ops' key that run
        r2 registered (keys are matched by name only).
    """
    client = _FakeClient()
    manager = SshKeyManager(client=client)
    manager.ensure(desired=CloudKeyPair(name="ops",
                                        public_key_material=_PUBLIC_KEY_A),
                   run_id="r2", aspects=None)
    manager.destroy(run_id="r1", names=["ops"], aspects=None)
    assert client.ssh_keys.deleted == [], \
        "run r1 deleted run r2's key: {}".format(client.ssh_keys.deleted)
    return


def _do_provisioner(*, spec: Any) -> Any:
    credential = DigitalOceanApiTokenCredential(
        identifier="do-test", categories=["cloud-venue"],
        token="dop_v1_testtoken", spaces_access_key="DO00TESTACCESSKEY",
        spaces_secret_key="test-spaces-secret")
    raw = MockDigitalOceanRawClient()
    client = DigitalOceanClient(credential=credential, raw_client=raw,
                                spaces_client=raw.spaces)
    prov = DigitalOceanCloudProvisioner(
        venue=CloudVenue(name="do-test", provider="digitalocean",
                         region="nyc3", credential="do-test"),
        credential=credential,
        region_config=DoRegionConfig(region="nyc3", spaces_region="nyc3",
                                     default_tags={"ccai:component": "test"}),
        spec=spec, client=client)
    rtnval = (prov, raw)
    return rtnval


def test_myt161_firewall_targets_only_the_runs_droplets():
    """
        MYT-161: a firewall's 'tags' select the droplets it applies to; no
        ownership tags are sent there, the firewall is attached to the
        droplets of the instances naming its group, and droplet tags use the
        legal wire encoding.
    """
    prov, raw = _do_provisioner(spec=basic_spec())
    prov.apply(aspects=ProvisioningAspects(runid="run-1"))
    firewalls = list(raw.store["firewalls"].values())
    droplets = list(raw.store["droplets"].values())
    assert len(firewalls) == 1 and len(droplets) == 1
    assert firewalls[0].get("tags", []) == []
    assert [str(d) for d in firewalls[0]["droplet_ids"]] == \
        [str(droplets[0]["id"])]
    for tag in droplets[0]["tags"]:
        assert _DO_TAG_PATTERN.match(tag) is not None, tag
    return


def test_myt161_user_tag_outside_charset_fails_validate():
    """
        MYT-161 (D42): a user tag DigitalOcean cannot hold is rejected in
        validate, never rewritten.
    """
    spec = basic_spec()
    spec.instances[0].tags = {"owner": "a.b@example.com"}
    prov, _raw = _do_provisioner(spec=spec)
    with testbase.raises(DoValidationError):
        prov.validate(aspects=ProvisioningAspects(runid="run-1"))
    return


def test_myt591_icmp_has_no_ports_and_icmpv6_is_rejected():
    """
        MYT-591: ICMP rules carry no ports, 'all' expands to tcp/udp/icmp,
        and icmpv6 is refused instead of being sent through.
    """
    client = _FakeClient()
    manager = FirewallManager(client=client)
    sg = CloudSecurityGroup(
        name="web", network="vpc-a",
        ingress_rules=[CloudIngressRule(protocol="icmp", from_port=0,
                                        to_port=0,
                                        source_cidrs=["0.0.0.0/0"])],
        egress_rules=[CloudEgressRule(protocol="all", from_port=0,
                                      to_port=65535,
                                      dest_cidrs=["10.0.0.0/8"])])
    manager.ensure(desired=sg, run_id="r1", default_tags={},
                   droplet_ids=[], aspects=None)
    body = client.firewalls.bodies[0]
    assert body["inbound_rules"] == [
        {"protocol": "icmp", "sources": {"addresses": ["0.0.0.0/0"]}}]
    assert sorted(r["protocol"] for r in body["outbound_rules"]) == \
        ["icmp", "tcp", "udp"]
    bad = CloudSecurityGroup(
        name="v6", network="vpc-a",
        ingress_rules=[CloudIngressRule(protocol="icmpv6", from_port=0,
                                        to_port=0, source_cidrs=["::/0"])])
    with testbase.raises(DoValidationError):
        manager.ensure(desired=bad, run_id="r1", default_tags={},
                       droplet_ids=[], aspects=None)
    return


def test_myt412_run_key_name_with_other_material_raises():
    """
        MYT-412 (D42 P2): the run's own key name holding other key material
        is a conflict, not adopted.
    """
    client = _FakeClient()
    manager = SshKeyManager(client=client)
    client.ssh_keys.items.append({
        "id": 77, "name": SshKeyManager.key_name(run_id="r1", name="ops"),
        "fingerprint": "00:11", "public_key": _PUBLIC_KEY_B})
    with testbase.raises(ProvisioningOwnershipError):
        manager.ensure(desired=CloudKeyPair(
            name="ops", public_key_material=_PUBLIC_KEY_A),
            run_id="r1", aspects=None)
    return


def test_legacy_tagged_droplet_is_destroyed():
    """
        D42 P1: a droplet tagged by an earlier release ('ccai:owner=<run>')
        is still found and destroyed for its run.
    """
    prov, raw = _do_provisioner(spec=None)
    raw.store["droplets"][501] = {
        "id": 501, "name": "old-web", "size_slug": "s-1vcpu-1gb",
        "tags": ["ccai:owned-by=codecraftai-provisioning",
                 "ccai:owner=run-1", "ccai:resource-name=old-web"],
        "networks": {"v4": []}}
    raw.store["droplets"][502] = {
        "id": 502, "name": "other", "size_slug": "s-1vcpu-1gb",
        "tags": ["ccai:owned-by=codecraftai-provisioning",
                 "ccai:owner=run-2"], "networks": {"v4": []}}
    prov.destroy(aspects=ProvisioningAspects(runid="run-1", confirm=True))
    assert sorted(raw.store["droplets"]) == [502]
    return
