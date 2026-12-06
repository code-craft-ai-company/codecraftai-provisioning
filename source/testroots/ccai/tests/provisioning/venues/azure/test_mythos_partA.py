"""
    .. module:: test_mythos_partA
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A fixes in the Azure venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import base64
import string

from typing import Any, List

from ccai.credentials.azureserviceprincipalcredential import (
    AzureServicePrincipalCredential
)
from ccai.errors.exceptions import ConfigurationError
from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.cloudinit.bootstrapsecrets import (
    BootstrapSecrets, bind_bootstrap_secrets
)
from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.azure.azurecloudprovisioner import (
    AzureCloudProvisioner
)
from ccai.provisioning.venues.azure.azureerrors import AzureValidationError
from ccai.provisioning.venues.azure.azureregionconfig import (
    AzureRegionConfig
)
from ccai.provisioning.venues.azure.azuresessionfactory import (
    AzureSessionFactory
)
from ccai.provisioning.venues.azure.resources.blobmanager import (
    legacy_storage_account_name, storage_account_name
)
from ccai.provisioning.venues.azure.resources.nsgmanager import (
    _ingress_rule_to_azure
)
from ccai.provisioning.venues.azure.resources.vmmanager import (
    generate_admin_password
)

from ccai.tests.provisioning.venues.azure._fakeazure import (
    FakeAzureWorld, FakeResource
)
from ccai.tests.provisioning.venues.azure._specfactory import basic_spec
from ccai.tests.provisioning.venues._vpncontrolplanedouble import (
    RecordingVPNControlPlane
)


_RUN_ID = "12345678-1234-4234-8234-123456789abc"
_RG = "rg-testrun01"
_WINDOWS = CloudImage(family="windows-server", version="2022",
                      architecture="x86_64")


def _provisioner(*, spec: Any, world: FakeAzureWorld,
                 vpn: Any = None) -> AzureCloudProvisioner:
    credential = AzureServicePrincipalCredential(
        identifier="azure-test", categories=["cloud-venue"],
        tenant_id="tenant-abc", client_id="client-abc",
        client_secret="secret-value")
    region = AzureRegionConfig(subscription_id="sub-test-0001",
                               location="eastus", resource_group=_RG,
                               default_tags={"ccai:component": "test"})
    venue = CloudVenue(name="azure-test", provider="azure",
                       account="sub-test-0001", region="eastus",
                       credential="azure-test")
    factory = AzureSessionFactory(credential=credential, region_config=region)
    factory.override_clients(resource=world.resource_client(),
                             network=world.network_client(),
                             compute=world.compute_client(),
                             storage=world.storage_client(),
                             dns=world.dns_client())
    rtnval = AzureCloudProvisioner(venue=venue, credential=credential,
                                   region_config=region, spec=spec,
                                   session_factory=factory,
                                   vpn_control_plane=vpn)
    return rtnval


def _aspects(*, runid: Any = _RUN_ID,
             confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm,
                                 verify_timeout=5.0, verify_interval=0.01)
    return rtnval


def _vm(world: FakeAzureWorld, name: str) -> Any:
    rtnval = world.vms["{}/{}".format(_RG, name)]
    return rtnval


# ----------------------------------------------------------------------
# MYT-010
# ----------------------------------------------------------------------

def test_generated_password_meets_complexity_and_is_random() -> None:
    """
        MYT-010: 24 characters, all four classes, never repeated.
    """
    first = generate_admin_password()
    second = generate_admin_password()
    assert first != second
    assert len(first) == 24
    assert any(ch in string.ascii_lowercase for ch in first)
    assert any(ch in string.ascii_uppercase for ch in first)
    assert any(ch in string.digits for ch in first)
    assert any(not ch.isalnum() for ch in first)
    return


def test_windows_password_is_delivered_once_and_kept_out_of_state() -> None:
    """
        MYT-010: the password is not derived from the run id, reaches the
        operator through the bound bootstrap-secret container exactly once,
        and is not in the resource attributes.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec(image=_WINDOWS)
    secrets = BootstrapSecrets()
    with bind_bootstrap_secrets(secrets):
        result = _provisioner(spec=spec, world=world).apply(
            aspects=_aspects())

    password = _vm(world, "inst-a").os_profile.admin_password
    assert _RUN_ID[:8] not in password
    taken = secrets.take_generated_secrets()
    assert taken == {"azure-test/inst-a/admin_password": password}
    assert secrets.take_generated_secrets() == {}
    assert password not in repr(secrets)
    for resource in result.created:
        assert password not in repr(resource.attributes)
    return


def test_windows_password_without_engine_is_taken_from_provisioner() -> None:
    """
        MYT-010: used directly (no engine binding), the provisioner keeps
        the password for one take_generated_secrets call.
    """
    world = FakeAzureWorld(location="eastus")
    provisioner = _provisioner(spec=basic_spec(image=_WINDOWS), world=world)
    provisioner.apply(aspects=_aspects())

    taken = provisioner.take_generated_secrets()
    assert list(taken.keys()) == ["azure-test/inst-a/admin_password"]
    assert provisioner.take_generated_secrets() == {}
    return


# ----------------------------------------------------------------------
# MYT-405
# ----------------------------------------------------------------------

def test_storage_account_names_are_distinct_per_bucket() -> None:
    """
        MYT-405: hashed names, 24 characters, distinct per bucket.
    """
    first = storage_account_name(run_id=_RUN_ID, name="logs")
    second = storage_account_name(run_id=_RUN_ID, name="models")
    assert first != second
    assert len(first) == 24 and first.isalnum() and first == first.lower()
    return


def test_legacy_storage_account_of_the_run_is_still_found() -> None:
    """
        MYT-405 / D42 P1: an account under the legacy name tagged for this
        run and bucket is adopted, not duplicated.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec()
    legacy = legacy_storage_account_name(run_id=_RUN_ID, name="bkta")
    world.storage_accounts["{}/{}".format(_RG, legacy)] = FakeResource(
        name=legacy, id="/fake/eastus/{}".format(legacy), tags={
            "ccai:owned-by": "codecraftai-provisioning",
            "ccai:owner": _RUN_ID, "ccai:resource-name": "bkta"})
    _provisioner(spec=spec, world=world).apply(aspects=_aspects())

    accounts = sorted(key.split("/")[1] for key in world.storage_accounts)
    assert accounts == [legacy]
    return


def test_foreign_storage_account_is_never_adopted() -> None:
    """
        D42 P2: an account under the run-scoped name with other tags raises.
    """
    world = FakeAzureWorld(location="eastus")
    current = storage_account_name(run_id=_RUN_ID, name="bkta")
    world.storage_accounts["{}/{}".format(_RG, current)] = FakeResource(
        name=current, id="/fake/eastus/{}".format(current),
        tags={"ccai:owner": "another-run"})
    with testbase.raises(ProvisioningOwnershipError):
        _provisioner(spec=basic_spec(), world=world).apply(
            aspects=_aspects())
    return


# ----------------------------------------------------------------------
# MYT-226 / MYT-276 / MYT-225
# ----------------------------------------------------------------------

def test_icmpv6_rule_raises_instead_of_widening() -> None:
    """
        MYT-226: no "*" protocol for a rule the NSG cannot express.
    """
    rule = CloudIngressRule(protocol="icmpv6", from_port=0, to_port=65535,
                            source_cidrs=["::/0"])
    with testbase.raises(AzureValidationError):
        _ingress_rule_to_azure(rule=rule, name="r0", priority=1000)
    return


def test_validate_rejects_icmpv6_and_group_references() -> None:
    """
        MYT-226 / MYT-276: validate() reports both.
    """
    spec = basic_spec()
    spec.security_groups = [CloudSecurityGroup(
        name="nsg-a", network="vnet-a", ingress_rules=[
            CloudIngressRule(protocol="icmpv6", from_port=0, to_port=65535,
                             source_cidrs=["::/0"]),
            CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                             source_sg="bastion")])]
    with testbase.raises(AzureValidationError) as caught:
        _provisioner(spec=spec, world=FakeAzureWorld()).validate(
            aspects=_aspects())
    text = str(caught.exception)
    assert "icmpv6" in text
    assert "source_sg" in text
    return


def test_each_nic_gets_its_instance_nsg() -> None:
    """
        MYT-225: an instance's NSG is on its own NIC; the subnet carries
        none.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec()
    spec.security_groups = [
        CloudSecurityGroup(name="web", network="vnet-a", ingress_rules=[
            CloudIngressRule(protocol="tcp", from_port=443, to_port=443,
                             source_cidrs=["0.0.0.0/0"])]),
        CloudSecurityGroup(name="db", network="vnet-a", ingress_rules=[
            CloudIngressRule(protocol="tcp", from_port=5432, to_port=5432,
                             source_cidrs=["10.0.0.0/16"])]),
    ]
    base = spec.instances[0]
    spec.instances = [
        CloudInstance(name="web1", profile_ref="default", image=base.image,
                      size=base.size, subnet="sub-a",
                      security_groups=["web"], keypair="kp-a"),
        CloudInstance(name="db1", profile_ref="default", image=base.image,
                      size=base.size, subnet="sub-a",
                      security_groups=["db"], keypair="kp-a"),
    ]
    spec.volumes = []
    _provisioner(spec=spec, world=world).apply(aspects=_aspects())

    nsg_id = {key.split("/")[-1]: value.id
              for key, value in world.nsgs.items()}
    web_nic = world.nics["{}/web1-nic".format(_RG)]
    db_nic = world.nics["{}/db1-nic".format(_RG)]
    assert web_nic.network_security_group.id == nsg_id["web"]
    assert db_nic.network_security_group.id == nsg_id["db"]
    for subnet in world.subnets.values():
        assert getattr(subnet, "network_security_group", None) is None
    return


def test_validate_rejects_two_groups_on_one_instance() -> None:
    """
        MYT-225: one NSG per NIC.
    """
    spec = basic_spec()
    spec.security_groups = list(spec.security_groups) + [
        CloudSecurityGroup(name="nsg-b", network="vnet-a", ingress_rules=[
            CloudIngressRule(protocol="tcp", from_port=80, to_port=80,
                             source_cidrs=["0.0.0.0/0"])])]
    spec.instances[0].security_groups = ["nsg-a", "nsg-b"]
    with testbase.raises(AzureValidationError):
        _provisioner(spec=spec, world=FakeAzureWorld()).validate(
            aspects=_aspects())
    return


# ----------------------------------------------------------------------
# MYT-159 / MYT-406 / MYT-157
# ----------------------------------------------------------------------

def test_vm_owns_its_os_disk_nic_and_public_ip() -> None:
    """
        MYT-159: delete options go with the VM; the public IP is destroyed
        and inventoried.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec()
    spec.instances[0].public_ip = True
    provisioner = _provisioner(spec=spec, world=world)
    provisioner.apply(aspects=_aspects())

    vm = _vm(world, "inst-a")
    assert vm.storage_profile.os_disk.delete_option == "Delete"
    assert vm.network_profile.network_interfaces[0]["delete_option"] == \
        "Delete"
    nic = world.nics["{}/inst-a-nic".format(_RG)]
    assert nic.ip_configurations[0]["public_ip_address"]["delete_option"] == \
        "Delete"
    kinds = {res.kind for res in provisioner.inventory(aspects=_aspects())}
    assert "public_ip" in kinds

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert len(world.public_ips) == 0
    return


def test_attached_volume_is_a_data_disk() -> None:
    """
        MYT-406: the managed disk is attached at create as LUN 0.
    """
    world = FakeAzureWorld(location="eastus")
    _provisioner(spec=basic_spec(), world=world).apply(aspects=_aspects())

    data_disks = _vm(world, "inst-a").storage_profile.data_disks
    disk_id = world.disks["{}/vol-a".format(_RG)].id
    assert len(data_disks) == 1
    assert data_disks[0]["lun"] == 0
    assert data_disks[0]["create_option"] == "Attach"
    assert data_disks[0]["managed_disk"]["id"] == disk_id
    return


def test_volume_added_to_existing_vm_is_reported() -> None:
    """
        MYT-406 / MYT-400: a volume that cannot be attached to an existing
        VM is an error, not a silent success.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec()
    volumes = list(spec.volumes)
    spec.volumes = []
    _provisioner(spec=spec, world=world).apply(aspects=_aspects())

    spec.volumes = volumes
    result = _provisioner(spec=spec, world=world).apply(aspects=_aspects())
    assert [entry["resource"] for entry in result.errors] == ["vol-a"]
    return


class _FailingDeleteOps:
    """
        Wraps a fake collection; begin_delete raises.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        return

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def begin_delete(self, **kwargs: Any) -> Any:
        raise RuntimeError("delete refused")


def test_destroy_sweeps_then_raises_and_keeps_the_resource_group() -> None:
    """
        MYT-157 / D42 P3: a failed delete is collected, the remaining steps
        run, the run's resource group is kept, and the failure is raised.
    """
    world = FakeAzureWorld(location="eastus")
    provisioner = _provisioner(spec=basic_spec(), world=world)
    provisioner.apply(aspects=_aspects())
    network = provisioner._session_factory.network_client()
    network.network_security_groups = _FailingDeleteOps(
        network.network_security_groups)

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))

    steps = [step for step, _ in caught.exception.failures]
    assert steps == ["sg nsg-a"]
    assert len(world.vms) == 0
    assert len(world.disks) == 0
    assert _RG in world.resource_groups
    return


# ----------------------------------------------------------------------
# MYT-076 / MYT-768 / MYT-589 / MYT-398 / MYT-075 / MYT-400
# ----------------------------------------------------------------------

def test_vpn_authkey_is_minted_and_hostname_rendered() -> None:
    """
        MYT-076 / MYT-768: minted key, shared hostname renderer.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{name}-{index}")
    vpn = RecordingVPNControlPlane(authkey_prefix="tskey-auth-AZ")
    _provisioner(spec=spec, world=world, vpn=vpn).apply(aspects=_aspects())

    decoded = base64.b64decode(
        _vm(world, "inst-a").os_profile.custom_data).decode("utf-8")
    assert "tskey-auth-AZ-1" in decoded
    assert "PLACEHOLDER" not in decoded
    assert "inst-a-0" in decoded
    return


def test_vpn_join_without_control_plane_raises() -> None:
    """
        MYT-076: no placeholder key.
    """
    with testbase.raises(ConfigurationError):
        _provisioner(spec=basic_spec(with_vpn=True),
                     world=FakeAzureWorld()).apply(aspects=_aspects())
    return


def test_missing_run_id_raises() -> None:
    """
        MYT-589: no "azure-<venue>" fallback.
    """
    with testbase.raises(SchemaSemanticError):
        _provisioner(spec=basic_spec(), world=FakeAzureWorld()).plan(
            aspects=_aspects(runid=None))
    return


def test_validate_rejects_reacquire() -> None:
    """
        MYT-398: REACQUIRE needs a reacquire hook this venue lacks.
    """
    spec = basic_spec(preemption=PreemptionPolicy.REACQUIRE)
    with testbase.raises(AzureValidationError) as caught:
        _provisioner(spec=spec, world=FakeAzureWorld()).validate(
            aspects=_aspects())
    assert "REACQUIRE" in str(caught.exception)
    return


def test_dns_is_an_update_and_kinds_are_declared() -> None:
    """
        MYT-075: DNS upserts are updates; inventory kinds exclude dns.
    """
    world = FakeAzureWorld(location="eastus")
    spec = basic_spec()
    spec.dns_records = [CloudDnsRecord(zone="example.com", name="api",
                                       record_type="A",
                                       values=["203.0.113.5"],
                                       ttl_seconds=300)]
    result = _provisioner(spec=spec, world=world).apply(aspects=_aspects())

    assert "dns" in {res.kind for res in result.updated}
    assert "dns" not in {res.kind for res in result.created}
    kinds = AzureCloudProvisioner.inventory_kinds()
    assert "dns" not in kinds and "public_ip" in kinds
    return


def test_unresolved_subnet_reference_is_an_error() -> None:
    """
        MYT-400: an unresolved reference is reported, not skipped.
    """
    spec = basic_spec()
    spec.instances[0].subnet = "missing"
    spec.volumes = []
    result = _provisioner(spec=spec, world=FakeAzureWorld()).apply(
        aspects=_aspects())
    names: List[str] = [entry["resource"] for entry in result.errors]
    assert names == ["inst-a"]
    return
