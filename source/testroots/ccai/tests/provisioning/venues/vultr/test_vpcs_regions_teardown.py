"""
    .. module:: test_vpcs_regions_teardown
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for Vultr VPC ownership on /vpcs (MYT-170),
               subnet-to-network placement (MYT-428), run-only DNS teardown
               (MYT-429) and the destroy sweep (MYT-602).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from types import SimpleNamespace

from ccai import testbase

from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
from ccai.provisioning.model.cloud.cloudstoragevolume import (
    CloudStorageVolume
)
from ccai.provisioning.model.cloud.cloudsubnet import CloudSubnet
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.vultr.vultrapplystages import VultrApplyStages
from ccai.provisioning.venues.vultr.vultrdestroystages import (
    VultrDestroyStages
)
from ccai.provisioning.venues.vultr.vultrerrors import VultrValidationError
from ccai.provisioning.venues.vultr.vultrtagtranslator import (
    OWNER_TAG_KEY, OWNER_TAG_VALUE, RUN_ID_TAG_KEY, VultrTagTranslator
)

from ccai.tests.provisioning.venues.vultr._specfactory import basic_spec
from ccai.tests.provisioning.venues.vultr.factories import create_vultr_fake_vultr


class _FakeVultr:
    """
        Stores objects with the fields the Vultr API returns (a VPC has no
        tags) and records the order of deletes.
    """

    _VPC_FIELDS = ("id", "region", "description", "v4_subnet",
                   "v4_subnet_mask")

    def __init__(self):
        self.store = {}
        self.counter = 0
        self.fail_deletes = False
        self.deleted = []

    def list_all(self, *, path, collection_key, **kwargs):
        rtnval = list(self.store.get(path, []))
        return rtnval

    def get(self, *, path, **kwargs):
        rtnval = {}
        return rtnval

    def post(self, *, path, json_body=None, **kwargs):
        self.counter += 1
        entry = dict(json_body or {})
        entry["id"] = "id-{}".format(self.counter)
        if path == "/vpcs":
            entry = {k: v for k, v in entry.items() if k in self._VPC_FIELDS}
            self.store.setdefault(path, []).append(entry)
            rtnval = {"vpc": entry}
            return rtnval
        self.store.setdefault(path, []).append(entry)
        rtnval = {"entry": entry}
        return rtnval

    def delete(self, *, path):
        if self.fail_deletes:
            raise RuntimeError("403 Forbidden: token lacks delete permission")
        self.deleted.append(path)
        _, _, entry_id = path.rpartition("/")
        for key, entries in self.store.items():
            self.store[key] = [e for e in entries if e.get("id") != entry_id]
        rtnval = {}
        return rtnval


def _owned(run_id):
    """
        The embedded owner tag text of a run.
    """
    rtnval = "{}={},{}={}".format(OWNER_TAG_KEY, OWNER_TAG_VALUE,
                                  RUN_ID_TAG_KEY, run_id)
    return rtnval


def _network_spec():
    """
        A spec with one network and nothing else.
    """
    rtnval = SimpleNamespace(
        networks=[CloudNetwork(name="vpc-a", cidr="10.0.0.0/16",
                               region="ewr")],
        subnets=[], security_groups=[], keypairs=[], instances=[],
        volumes=[], buckets=[], dns_records=[])
    return rtnval


# ---------------------------------------------------------------- MYT-170

def test_vpc_is_found_again_on_reapply() -> None:
    """
        MYT-170: a VPC stores no tags; the owner tags ride in its
        description, so a second apply finds the run's VPC.
    """
    client = _FakeVultr()
    stages = VultrApplyStages(client=client, resolver=None)
    stages.apply_network_and_firewall(spec=_network_spec(), run_id="run-1",
                                      default_tags={})
    second = stages.apply_network_and_firewall(spec=_network_spec(),
                                               run_id="run-1",
                                               default_tags={})
    assert len(client.store["/vpcs"]) == 1, client.store["/vpcs"]
    assert second["skipped"] == ["vpc-a"]
    sent = client.store["/vpcs"][0]
    assert sent["v4_subnet"] == "10.0.0.0" and sent["v4_subnet_mask"] == 16
    return


def test_another_runs_vpc_is_not_adopted() -> None:
    """
        MYT-170: a VPC described for another run is not this run's.
    """
    client = _FakeVultr()
    stages = VultrApplyStages(client=client, resolver=None)
    stages.apply_network_and_firewall(spec=_network_spec(), run_id="run-2",
                                      default_tags={})
    stages.apply_network_and_firewall(spec=_network_spec(), run_id="run-1",
                                      default_tags={})
    assert len(client.store["/vpcs"]) == 2
    return


def _legacy_vpc(*, run_id, vpc_id="vpc2-legacy"):
    """
        A VPC 2.0 entry as an earlier release created it for a run (the
        owner tags in its stored ``tags`` list, a bare-name description).
    """
    rtnval = {"id": vpc_id, "region": "ewr", "description": "vpc-a",
              "ip_block": "10.0.0.0", "prefix_length": 16,
              "tags": VultrTagTranslator.base_resource_tags(
                  run_id=run_id, resource_name="vpc-a",
                  resource_kind="network", extra={}, defaults={})}
    return rtnval


@testbase.attach.parameter(create_vultr_fake_vultr, identifier="fake_vultr")
def test_a_runs_legacy_vpc2_vpc_keeps_working(fake_vultr, provisioner_factory,
                                              aspects,
                                              confirm_aspects) -> None:
    """
        MYT-170 (D42 P1): a run's VPC created through /vpc2 by an earlier
        release is planned as SKIP, reused by apply (instances attach with
        attach_vpc2, no /vpcs duplicate), inventoried, and deleted by
        destroy through /vpc2.
    """
    fake, client = fake_vultr
    fake.legacy_vpcs.append(_legacy_vpc(run_id="testrun01"))
    sent = []
    original_post = client.post

    def recording_post(*, path, json_body=None, **kwargs):
        if path == "/instances":
            sent.append(json_body)
        rtnval = original_post(path=path, json_body=json_body, **kwargs)
        return rtnval

    client.post = recording_post
    provisioner = provisioner_factory(client=client, spec=basic_spec())

    plan = provisioner.plan(aspects=aspects)
    network_actions = [a for a in plan.actions if a.resource_kind == "network"]
    assert [a.intent for a in network_actions] == ["skip"]

    result = provisioner.apply(aspects=aspects)
    assert "vpc-a" in result.skipped
    assert fake.vpcs == []
    assert sent[0]["attach_vpc2"] == ["vpc2-legacy"]
    assert "attach_vpc" not in sent[0]

    inventory = provisioner.inventory(aspects=aspects)
    assert "vpc2-legacy" in [r.venue_id for r in inventory
                             if r.kind == "network"]

    provisioner.destroy(aspects=confirm_aspects)
    assert fake.legacy_vpcs == []
    return


@testbase.attach.parameter(create_vultr_fake_vultr, identifier="fake_vultr")
def test_another_runs_legacy_vpc2_vpc_is_left_alone(fake_vultr,
                                                    provisioner_factory,
                                                    aspects,
                                                    confirm_aspects) -> None:
    """
        MYT-170 (D42 P2): a /vpc2 VPC of another run, or one without owner
        markers, is neither reused nor deleted; apply creates the run's own
        VPC on /vpcs.
    """
    fake, client = fake_vultr
    fake.legacy_vpcs.append(_legacy_vpc(run_id="other-run", vpc_id="vpc2-a"))
    fake.legacy_vpcs.append({"id": "vpc2-b", "region": "ewr",
                             "description": "vpc-a"})
    provisioner = provisioner_factory(client=client, spec=basic_spec())
    provisioner.apply(aspects=aspects)
    assert len(fake.vpcs) == 1

    provisioner.destroy(aspects=confirm_aspects)
    assert [v["id"] for v in fake.legacy_vpcs] == ["vpc2-a", "vpc2-b"]
    assert fake.vpcs == []
    return


# ---------------------------------------------------------------- MYT-428

def _two_network_spec():
    """
        basic_spec() with a second network in another region and the
        instance on a subnet of it.
    """
    spec = basic_spec()
    spec.networks.append(CloudNetwork(name="vpc-b", cidr="10.1.0.0/16",
                                      region="lax"))
    spec.subnets.append(CloudSubnet(name="sb", network="vpc-b",
                                    cidr="10.1.1.0/24", zone="lax"))
    spec.instances[0].subnet = "sb"
    rtnval = spec
    return rtnval


def test_instance_region_follows_its_subnet_network() -> None:
    """
        MYT-428: instance.subnet names a CloudSubnet, not a CloudNetwork.
    """
    spec = SimpleNamespace(
        networks=[SimpleNamespace(name="a", region="ewr"),
                  SimpleNamespace(name="b", region="lax")],
        subnets=[SimpleNamespace(name="sb", network="b")])
    instance = SimpleNamespace(name="i", subnet="sb")
    assert VultrApplyStages._instance_region(instance=instance,
                                             spec=spec) == "lax"
    return


@testbase.attach.parameter(create_vultr_fake_vultr, identifier="fake_vultr")
def test_instance_joins_its_subnets_vpc_and_region(fake_vultr,
                                                   provisioner_factory,
                                                   aspects) -> None:
    """
        MYT-428: the instance is created in the subnet network's region and
        attached to that network's VPC only.
    """
    fake, client = fake_vultr
    sent = []
    original_post = client.post

    def recording_post(*, path, json_body=None, **kwargs):
        if path == "/instances":
            sent.append(json_body)
        rtnval = original_post(path=path, json_body=json_body, **kwargs)
        return rtnval

    client.post = recording_post
    provisioner_factory(client=client,
                        spec=_two_network_spec()).apply(aspects=aspects)

    vpc_b = [v["id"] for v in fake.vpcs if v["region"] == "lax"]
    assert sent[0]["region"] == "lax"
    assert sent[0]["attach_vpc"] == vpc_b
    assert "attach_vpc2" not in sent[0]
    return


def test_block_region_follows_its_instance() -> None:
    """
        MYT-428: a volume is placed in its instance's region, not the
        first network's.
    """
    spec = _two_network_spec()
    volume = CloudStorageVolume(name="data", size_gb=10,
                                attached_to=spec.instances[0].name)
    assert VultrApplyStages._block_region(volume=volume, spec=spec) == "lax"
    return


@testbase.attach.parameter(create_vultr_fake_vultr, identifier="fake_vultr")
def test_validate_rejects_an_unresolvable_subnet(fake_vultr,
                                                 provisioner_factory,
                                                 aspects) -> None:
    """
        MYT-428: a subnet that names nothing is a validate error, not a
        silent first-network placement.
    """
    _, client = fake_vultr
    spec = basic_spec()
    spec.instances[0].subnet = "nowhere"
    with testbase.raises(VultrValidationError) as caught:
        provisioner_factory(client=client, spec=spec).validate(
            aspects=aspects)
    assert "nowhere" in str(caught.exception)
    return


# ---------------------------------------------------------------- MYT-429

def test_destroy_keeps_records_the_run_did_not_create() -> None:
    """
        MYT-429: only the declared record values are deleted.
    """
    client = _FakeVultr()
    client.store["/domains/example.com/records"] = [
        {"id": "r-spf", "name": "", "type": "TXT", "data": "v=spf1 -all"},
        {"id": "r-run", "name": "", "type": "TXT", "data": "challenge-token"},
    ]
    record = SimpleNamespace(zone="example.com", name="", record_type="TXT",
                             values=["challenge-token"])
    VultrDestroyStages(client=client)._destroy_dns_record(record=record)
    remaining = [e["id"] for e in client.store["/domains/example.com/records"]]
    assert remaining == ["r-spf"], remaining
    return


def test_dns_delete_failure_is_surfaced() -> None:
    """
        MYT-429: a failing DNS delete is no longer swallowed.
    """
    client = _FakeVultr()
    client.store["/domains/example.com/records"] = [
        {"id": "r-run", "name": "", "type": "TXT", "data": "token"}]
    client.fail_deletes = True
    spec = SimpleNamespace(dns_records=[SimpleNamespace(
        zone="example.com", name="", record_type="TXT", values=["token"])])
    with testbase.raises(ProvisioningDestroyError) as caught:
        VultrDestroyStages(client=client).destroy(spec=spec, run_id="run-1")
    assert "r-run" in str(caught.exception)
    return


# ---------------------------------------------------------------- MYT-602

def test_destroy_reports_failed_deletes() -> None:
    """
        MYT-602: destroy does not report a clean teardown when every delete
        fails.
    """
    client = _FakeVultr()
    client.store["/firewalls"] = [
        {"id": "fw-1", "description": "sg-a|{}".format(_owned("run-1"))}]
    client.fail_deletes = True
    with testbase.raises(ProvisioningDestroyError):
        VultrDestroyStages(client=client).destroy(spec=None, run_id="run-1")
    return


def test_destroy_sweeps_past_a_failure() -> None:
    """
        MYT-602 (D42 P3): one failing delete does not stop the others.
    """
    client = _FakeVultr()
    client.store["/firewalls"] = [
        {"id": "fw-1", "description": "sg-a|{}".format(_owned("run-1"))}]
    client.store["/ssh-keys"] = [
        {"id": "key-1", "name": "kp|{}".format(_owned("run-1"))}]
    original_delete = client.delete

    def delete(*, path):
        if path.startswith("/ssh-keys"):
            raise RuntimeError("key in use")
        rtnval = original_delete(path=path)
        return rtnval

    client.delete = delete
    with testbase.raises(ProvisioningDestroyError):
        VultrDestroyStages(client=client).destroy(spec=None, run_id="run-1")
    assert client.store["/firewalls"] == []
    return


def test_instances_are_deleted_before_their_blocks() -> None:
    """
        MYT-602: instances go first (and are waited on) so their block
        storage is detached before the block delete.
    """
    client = _FakeVultr()
    client.store["/instances"] = [
        {"id": "inst-1", "label": "node", "tags": _owned("run-1").split(",")}]
    client.store["/blocks"] = [
        {"id": "blk-1", "label": "data|{}".format(_owned("run-1")),
         "attached_to_instance": ""}]
    VultrDestroyStages(client=client).destroy(
        spec=None, run_id="run-1",
        aspects=SimpleNamespace(verify_timeout=1.0, verify_interval=0.01))
    assert client.deleted.index("/instances/inst-1") < \
        client.deleted.index("/blocks/blk-1")
    return


@testbase.attach.parameter(create_vultr_fake_vultr, identifier="fake_vultr")
def test_vpn_join_without_control_plane_launches_nothing(
        fake_vultr, provisioner_factory, aspects) -> None:
    """
        MYT-076 (engine helper): a vpn_join without a control plane raises
        ConfigurationError instead of booting with an empty auth key.
    """
    from ccai.errors.exceptions import ConfigurationError

    fake, client = fake_vultr
    with testbase.raises(ConfigurationError):
        provisioner_factory(client=client,
                            spec=basic_spec(with_vpn=True)).apply(
                                aspects=aspects)
    assert fake.instances == []
    return
