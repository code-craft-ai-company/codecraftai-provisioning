"""
    .. module:: test_mythos_partA
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A fixes in the Google
        Cloud venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


from typing import Any, Dict, List

from ccai.credentials.gcpserviceaccountkeycredential import (
    GcpServiceAccountKeyCredential
)
from ccai.errors.exceptions import ConfigurationError
from ccai.interfaces.cloudacceleratorspec import CloudAcceleratorSpec
from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudsubnet import CloudSubnet
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.google.gcperrors import GcpValidationError
from ccai.provisioning.venues.google.gcpidempotency import belongs_to_run
from ccai.provisioning.venues.google.gcpregionconfig import GcpRegionConfig
from ccai.provisioning.venues.google.gcpsessionfactory import SERVICE_DNS
from ccai.provisioning.venues.google.gcptagging import (
    base_resource_labels, owner_description, owner_resource_name
)
from ccai.provisioning.venues.google.googlecloudprovisioner import (
    GoogleCloudProvisioner
)
from ccai.provisioning.venues.google.resources.firewallmanager import (
    _ingress_rule_to_firewall_allowed, security_group_tag
)

from ccai.tests.provisioning.venues.gcp.factories import install_fakes
from ccai.tests.provisioning.venues.gcp._specfactory import basic_spec
from ccai.tests.provisioning.venues._vpncontrolplanedouble import (
    RecordingVPNControlPlane
)


_RUN_ID = "testrun01"


def _provisioner(*, spec: Any, vpn: Any = None) -> Any:
    credential = GcpServiceAccountKeyCredential(
        identifier="gcp-test", categories=["cloud-venue"],
        project_id="codecraftai-test",
        client_email="svc@codecraftai-test.iam.gserviceaccount.com",
        private_key_id="abcdef0123456789",
        private_key=("-----BEGIN PRIVATE KEY-----\nFAKE\n"
                     "-----END PRIVATE KEY-----\n"))
    region = GcpRegionConfig(project="codecraftai-test", region="us-central1",
                             zone="us-central1-a",
                             default_tags={"ccai:component": "test"})
    venue = CloudVenue(name="gcp-test", provider="gcp",
                       account="codecraftai-test", region="us-central1",
                       credential="gcp-test")
    provisioner = GoogleCloudProvisioner(venue=venue, credential=credential,
                                         region_config=region, spec=spec,
                                         vpn_control_plane=vpn)
    fakes = install_fakes(provisioner=provisioner)
    rtnval = (provisioner, fakes)
    return rtnval


def _aspects(*, runid: Any = _RUN_ID,
             confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm,
                                 verify_timeout=5.0, verify_interval=0.01)
    return rtnval


def _instance_bodies(fakes: Any) -> List[Dict[str, Any]]:
    rtnval = list(fakes["compute"]["instances"]._items.values())
    return rtnval


def _firewall_bodies(fakes: Any) -> List[Dict[str, Any]]:
    rtnval = list(fakes["compute"]["firewalls"]._items.values())
    return rtnval


# ----------------------------------------------------------------------
# NEW-A3 / MYT-080
# ----------------------------------------------------------------------

def test_instance_body_uses_rest_field_names() -> None:
    """
        NEW-A3: the insert body uses the Compute REST JSON names.
    """
    spec = basic_spec()
    spec.instances[0].public_ip = True
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    body = _instance_bodies(fakes)[0]
    assert body["machineType"].endswith("/machineTypes/e2-standard-2")
    assert "machine_type" not in body
    assert body["disks"][0]["initializeParams"]["sourceImage"]
    assert body["disks"][0]["autoDelete"] is True
    assert body["networkInterfaces"][0]["accessConfigs"][0]["type"] == \
        "ONE_TO_ONE_NAT"
    assert body["scheduling"]["provisioningModel"] == "STANDARD"
    return


def test_bundled_gpu_machine_type_has_no_guest_accelerator() -> None:
    """
        MYT-080: g2 carries its L4; no guestAccelerators naming the machine
        type, and the instance terminates on host maintenance.
    """
    accel = CloudAcceleratorSpec(kind="GPU", model="L4", count=1,
                                 memory_gb=24)
    spec = basic_spec(instance_size="g2-standard-4", accelerators=[accel])
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    body = _instance_bodies(fakes)[0]
    assert "guestAccelerators" not in body
    assert body["scheduling"]["onHostMaintenance"] == "TERMINATE"
    return


# ----------------------------------------------------------------------
# MYT-225 / MYT-276 / MYT-415
# ----------------------------------------------------------------------

def test_firewall_rules_target_their_group_members() -> None:
    """
        MYT-225: rules carry the group's target tag; the instance has it.
    """
    provisioner, fakes = _provisioner(spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    tag = security_group_tag(run_id=_RUN_ID, name="sg-a")
    for body in _firewall_bodies(fakes):
        assert body["targetTags"] == [tag]
        assert body["sourceRanges"] == ["0.0.0.0/0"]
    assert _instance_bodies(fakes)[0]["tags"]["items"] == [tag]
    return


def test_source_group_rule_uses_source_tags() -> None:
    """
        MYT-276: a source_sg rule filters by the source group's tag.
    """
    spec = basic_spec()
    spec.security_groups = [
        CloudSecurityGroup(name="sg-a", network="vpc-a", ingress_rules=[
            CloudIngressRule(protocol="tcp", from_port=5432, to_port=5432,
                             source_sg="sg-b")]),
        CloudSecurityGroup(name="sg-b", network="vpc-a", ingress_rules=[]),
    ]
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.validate(aspects=_aspects())
    provisioner.apply(aspects=_aspects())

    body = _firewall_bodies(fakes)[0]
    assert body["sourceTags"] == [security_group_tag(run_id=_RUN_ID,
                                                     name="sg-b")]
    assert "sourceRanges" not in body
    return


def test_validate_rejects_dest_sg_and_unknown_source_group() -> None:
    """
        MYT-276: dest_sg cannot be expressed; unknown groups are errors.
    """
    spec = basic_spec()
    spec.security_groups = [CloudSecurityGroup(
        name="sg-a", network="vpc-a",
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=1,
                                        to_port=1, source_sg="nope")],
        egress_rules=[CloudEgressRule(protocol="tcp", from_port=443,
                                      to_port=443, dest_sg="sg-a")])]
    provisioner, _ = _provisioner(spec=spec)
    with testbase.raises(GcpValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    text = str(caught.exception)
    assert "dest_sg" in text and "nope" in text
    return


def test_icmp_has_no_ports_and_icmpv6_is_protocol_58() -> None:
    """
        MYT-415: ports only for tcp/udp/sctp.
    """
    icmp = _ingress_rule_to_firewall_allowed(CloudIngressRule(
        protocol="icmp", from_port=0, to_port=65535,
        source_cidrs=["10.0.0.0/8"]))
    assert icmp == {"IPProtocol": "icmp"}
    icmpv6 = _ingress_rule_to_firewall_allowed(CloudIngressRule(
        protocol="icmpv6", from_port=0, to_port=0,
        source_cidrs=["::/0"]))
    assert icmpv6 == {"IPProtocol": "58"}
    tcp = _ingress_rule_to_firewall_allowed(CloudIngressRule(
        protocol="tcp", from_port=8000, to_port=8080,
        source_cidrs=["10.0.0.0/8"]))
    assert tcp == {"IPProtocol": "tcp", "ports": ["8000-8080"]}
    return


def test_egress_rules_are_rendered() -> None:
    """
        MYT-415: an egress rule becomes an EGRESS firewall.
    """
    spec = basic_spec()
    sg = spec.security_groups[0]
    spec.security_groups = [CloudSecurityGroup(
        name=sg.name, network=sg.network,
        ingress_rules=list(sg.ingress_rules),
        egress_rules=[CloudEgressRule(protocol="tcp", from_port=443,
                                      to_port=443,
                                      dest_cidrs=["10.0.0.0/8"])])]
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    egress = [b for b in _firewall_bodies(fakes)
              if b["direction"] == "EGRESS"]
    assert len(egress) == 1
    assert egress[0]["destinationRanges"] == ["10.0.0.0/8"]
    assert egress[0]["allowed"] == [{"IPProtocol": "tcp", "ports": ["443"]}]
    return


# ----------------------------------------------------------------------
# MYT-416 / MYT-406 / MYT-079
# ----------------------------------------------------------------------

def test_key_pair_is_installed_as_ssh_keys_metadata() -> None:
    """
        MYT-416: the instance's key pair lands in ``ssh-keys``.
    """
    spec = basic_spec()
    spec.keypairs = [CloudKeyPair(
        name="ops", public_key_material="ssh-ed25519 AAAAexample ops@host")]
    spec.instances[0].keypair = "ops"
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    items = _instance_bodies(fakes)[0]["metadata"]["items"]
    values = {item["key"]: item["value"] for item in items}
    assert values["ssh-keys"] == "ccai:ssh-ed25519 AAAAexample ops@host"
    return


def test_validate_rejects_unknown_key_pair() -> None:
    """
        MYT-416: a dangling key pair reference fails validate.
    """
    spec = basic_spec()
    spec.instances[0].keypair = "missing"
    provisioner, _ = _provisioner(spec=spec)
    with testbase.raises(GcpValidationError):
        provisioner.validate(aspects=_aspects())
    return


def test_volume_is_attached_inline_in_its_instance_zone() -> None:
    """
        MYT-406: the disk is created in the instance's zone and attached in
        the insert body.
    """
    spec = basic_spec()
    spec.subnets = [CloudSubnet(name="sub-a", network="vpc-a",
                                cidr="10.0.1.0/24", zone="us-central1-b",
                                public=True)]
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    disk_keys = list(fakes["compute"]["disks"]._items.keys())
    assert len(disk_keys) == 1 and disk_keys[0].startswith("us-central1-b")
    disks = _instance_bodies(fakes)[0]["disks"]
    assert len(disks) == 2
    assert disks[1]["deviceName"] == "vol-a"
    assert disks[1]["source"].endswith("/zones/us-central1-b/disks/"
                                       "codecraftai-testrun01-vol-a")
    return


def test_volume_added_to_existing_instance_is_reported() -> None:
    """
        MYT-406: the client cannot attach to a running instance.
    """
    spec = basic_spec()
    volumes = list(spec.volumes)
    spec.volumes = []
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    provisioner._spec.volumes = volumes
    result = provisioner.apply(aspects=_aspects())
    assert [entry["resource"] for entry in result.errors] == ["vol-a"]
    return


def test_destroy_and_inventory_cover_every_subnet_zone() -> None:
    """
        MYT-079: a subnet outside the default zone is swept and listed.
    """
    spec = basic_spec()
    spec.subnets = [CloudSubnet(name="sub-a", network="vpc-a",
                                cidr="10.0.1.0/24", zone="us-central1-b",
                                public=True)]
    provisioner, fakes = _provisioner(spec=spec)
    provisioner.apply(aspects=_aspects())

    kinds = {res.kind for res in provisioner.inventory(aspects=_aspects())}
    assert {"instance", "volume"} <= kinds

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert len(fakes["compute"]["instances"]._items) == 0
    assert len(fakes["compute"]["disks"]._items) == 0
    assert len(fakes["compute"]["networks"]._items) == 0
    return


class _RefusingDelete:
    """
        Wraps a fake store; ``delete`` raises.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        return

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def delete(self, **kwargs: Any) -> Any:
        raise RuntimeError("delete refused")


def test_destroy_sweeps_then_raises() -> None:
    """
        MYT-157 / D42 P3: a failed delete is collected, later steps still
        run, and the failure is raised.
    """
    provisioner, fakes = _provisioner(spec=basic_spec())
    provisioner.apply(aspects=_aspects())
    fakes["compute"]["firewalls"] = _RefusingDelete(
        fakes["compute"]["firewalls"])

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))

    steps = [step for step, _ in caught.exception.failures]
    assert steps == ["firewall codecraftai-testrun01-sg-a-0"]
    assert len(fakes["compute"]["instances"]._items) == 0
    assert len(fakes["compute"]["disks"]._items) == 0
    return


# ----------------------------------------------------------------------
# MYT-414
# ----------------------------------------------------------------------

def test_sanitised_run_id_still_owns_its_resources() -> None:
    """
        MYT-414: a run id that needs sanitising matches its labels, and the
        original resource name is read back losslessly.
    """
    labels = base_resource_labels(run_id="Run.2026", resource_name="Web.1",
                                  resource_kind="instance", defaults={})
    assert belongs_to_run(labels=labels, run_id="Run.2026")
    assert not belongs_to_run(labels=labels, run_id="other")

    description = owner_description(run_id="Run.2026", resource_name="Web.1",
                                    resource_kind="firewall", defaults={})
    assert owner_resource_name(description=description) == "Web.1"
    return


# ----------------------------------------------------------------------
# MYT-076 / MYT-768 / MYT-589 / MYT-398 / MYT-075 / MYT-400
# ----------------------------------------------------------------------

def test_vpn_authkey_is_minted_and_hostname_rendered() -> None:
    """
        MYT-076 / MYT-768: minted key, shared hostname renderer.
    """
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{name}-{index}")
    vpn = RecordingVPNControlPlane(authkey_prefix="tskey-auth-GCP")
    provisioner, fakes = _provisioner(spec=spec, vpn=vpn)
    provisioner.apply(aspects=_aspects())

    items = _instance_bodies(fakes)[0]["metadata"]["items"]
    user_data = {item["key"]: item["value"] for item in items}["user-data"]
    assert "tskey-auth-GCP-1" in user_data
    assert "PLACEHOLDER" not in user_data
    assert "inst-a-0" in user_data

    # A re-apply of the existing instance mints nothing new.
    provisioner.apply(aspects=_aspects())
    assert len(vpn.mint_calls) == 1
    return


def test_vpn_join_without_control_plane_raises() -> None:
    """
        MYT-076: no placeholder key.
    """
    provisioner, _ = _provisioner(spec=basic_spec(with_vpn=True))
    with testbase.raises(ConfigurationError):
        provisioner.apply(aspects=_aspects())
    return


def test_unknown_hostname_token_raises() -> None:
    """
        MYT-768: an unknown token fails rather than leaking into the name.
    """
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{zone}-{name}")
    provisioner, _ = _provisioner(spec=spec, vpn=RecordingVPNControlPlane())
    with testbase.raises(SchemaSemanticError):
        provisioner.apply(aspects=_aspects())
    return


def test_missing_run_id_raises() -> None:
    """
        MYT-589: no "gcp-<venue>" fallback.
    """
    provisioner, _ = _provisioner(spec=basic_spec())
    with testbase.raises(SchemaSemanticError):
        provisioner.apply(aspects=_aspects(runid=None))
    return


def test_validate_rejects_reacquire_and_twingate() -> None:
    """
        MYT-398 / D42: REACQUIRE and Twingate joins fail validate.
    """
    spec = basic_spec(preemption=PreemptionPolicy.REACQUIRE)
    provisioner, _ = _provisioner(spec=spec)
    with testbase.raises(GcpValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "REACQUIRE" in str(caught.exception)

    spec = basic_spec()
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="twingate", control_plane_credential="tg-cred",
        hostname_template="{name}", connector_only=True)
    provisioner, _ = _provisioner(spec=spec)
    with testbase.raises(GcpValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "Twingate" in str(caught.exception)
    return


class _FakeDnsZone:
    """
        Minimal Cloud DNS zone for the upsert path.
    """

    def __init__(self) -> None:
        self.added: List[Any] = []
        return

    def resource_record_set(self, name: str, record_type: str, ttl: int,
                            values: List[str]) -> Any:
        return (name, record_type, ttl, list(values))

    def list_resource_record_sets(self) -> List[Any]:
        return []

    def changes(self) -> Any:
        zone = self

        class _Changes:
            def delete_record_set(self, record: Any) -> None:
                return

            def add_record_set(self, record: Any) -> None:
                zone.added.append(record)
                return

            def create(self) -> None:
                return

        return _Changes()


class _FakeDnsClient:
    """
        Cloud DNS client returning one shared zone.
    """

    def __init__(self) -> None:
        self.zone_obj = _FakeDnsZone()
        return

    def zone(self, name: str) -> Any:
        return self.zone_obj


def test_dns_is_an_update_and_kinds_are_declared() -> None:
    """
        MYT-075: DNS upserts are updates; inventory kinds exclude dns.
    """
    spec = basic_spec()
    spec.dns_records = [CloudDnsRecord(zone="example-com", name="api",
                                       record_type="A",
                                       values=["203.0.113.5"],
                                       ttl_seconds=300)]
    provisioner, _ = _provisioner(spec=spec)
    provisioner.session_factory.set_client(service_name=SERVICE_DNS,
                                           client=_FakeDnsClient())
    result = provisioner.apply(aspects=_aspects())

    assert "dns" in {res.kind for res in result.updated}
    assert "dns" not in {res.kind for res in result.created}
    kinds = GoogleCloudProvisioner.inventory_kinds()
    assert "dns" not in kinds and "firewall" in kinds
    return


def test_unresolved_subnet_reference_is_an_error() -> None:
    """
        MYT-400: an unresolved reference is reported, not skipped.
    """
    spec = basic_spec()
    spec.instances[0].subnet = "missing"
    spec.volumes = []
    provisioner, _ = _provisioner(spec=spec)
    result = provisioner.apply(aspects=_aspects())
    names: List[str] = [entry["resource"] for entry in result.errors]
    assert names == ["inst-a"]
    return
