"""
    .. module:: test_ownership_and_waits
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for Nebius security-group rules, reference
               resolution, run-scoped ownership and operation waits.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.nebius.nebiuscloudprovisioner import (
    NebiusCloudProvisioner
)
from ccai.provisioning.venues.nebius.nebiuserrors import (
    NebiusValidationError
)
from ccai.provisioning.venues.nebius.nebiusownership import (
    run_key_name, run_vpc_name
)
from ccai.restclient.nebius.model.nebiussshkey import NebiusSshKey
from ccai.restclient.nebius.model.nebiusvpc import NebiusVpc

from ccai.tests.provisioning.venues.nebius._mockclient import (
    MockNebiusClient
)
from ccai.tests.provisioning.venues.nebius._specfactory import basic_spec


_RUN_ID = "nebrun01"


def _venue() -> CloudVenue:
    """
        Build the test venue.
    """
    rtnval = CloudVenue(name="nebius-test", provider="nebius",
                        account="proj-test", region="eu-north1",
                        credential="nebius-test")
    return rtnval


def _aspects(confirm: bool = False) -> ProvisioningAspects:
    """
        Build aspects carrying the test run id.
    """
    rtnval = ProvisioningAspects(runid=_RUN_ID, confirm=confirm)
    return rtnval


class _Handle:
    """
        A task handle that records whether it was waited on.
    """

    def __init__(self, registry):
        self.waited = False
        registry.append(self)

    def wait(self, *args, **kwargs):
        from ccai.interfaces.itaskhandle import TaskResult, TaskState
        self.waited = True
        rtnval = TaskResult(task_id="op", state=TaskState.SUCCEEDED)
        return rtnval


def test_security_group_rules_are_sent() -> None:
    """
        MYT-227: the declared ingress rules reach the security group.
    """
    client = MockNebiusClient()
    sent = []
    original = client.security_groups.create

    def recording_create(*, spec, aspects=None):
        sent.append(spec)
        rtnval = original(spec=spec, aspects=aspects)
        return rtnval

    client.security_groups.create = recording_create
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    assert len(sent) == 1
    rules = sent[0].ingress_rules
    assert len(rules) == 1
    assert rules[0]["protocol"] == "TCP"
    assert rules[0]["from_port"] == 22 and rules[0]["to_port"] == 22
    assert rules[0]["source_cidrs"] == ["0.0.0.0/0"]
    return


def test_reapply_does_not_rewrite_unchanged_rules() -> None:
    """
        MYT-227: a re-apply with unchanged rules makes no set_rules call.
    """
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    calls = []
    client.security_groups.set_rules = \
        lambda **kwargs: calls.append(kwargs)
    provisioner.apply(aspects=_aspects())
    assert calls == []
    return


def test_instance_security_groups_are_attached() -> None:
    """
        MYT-227 (D47 lifted, D81): validate accepts instance security
        groups; apply creates the declared group and attaches it to the
        instance's network interface.
    """
    spec = basic_spec()
    spec.instances[0].security_groups = ["sg-a"]
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=spec)
    provisioner.validate(aspects=_aspects())
    provisioner.apply(aspects=_aspects())

    assert len(client.state.security_groups) == 1
    sg_id = client.state.security_groups[0].id
    assert client.state.vms[0].security_group_ids == [sg_id]
    return


def test_undeclared_instance_security_group_is_refused() -> None:
    """
        MYT-227: an instance naming a security group the spec does not
        declare is refused by validate and apply, and nothing is created.
    """
    spec = basic_spec()
    spec.instances[0].security_groups = ["sg-missing"]
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=spec)
    with testbase.raises(NebiusValidationError):
        provisioner.validate(aspects=_aspects())
    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vpcs) == 0
    return


def test_unresolvable_subnet_is_not_a_silent_success() -> None:
    """
        MYT-424: an instance whose subnet does not resolve fails validate
        and apply instead of being skipped silently.
    """
    spec = basic_spec()
    spec.instances[0].subnet = "sub-A"
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "sub-A" in str(caught.exception)

    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.disks) == 0
    return


def test_destroy_keeps_a_preexisting_ssh_key() -> None:
    """
        MYT-425: destroy does not delete an SSH key the run did not create;
        the run registers and removes its own run-scoped key.
    """
    client = MockNebiusClient()
    client.state.ssh_keys.append(NebiusSshKey(
        id="key-operator", name="kp-a", public_key="ssh-ed25519 AAAA op",
        fingerprint="fp-op"))
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    names = sorted(key.name for key in client.state.ssh_keys)
    assert names == sorted(["kp-a", run_key_name(keypair_name="kp-a",
                                                 run_id=_RUN_ID)])

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert [k.id for k in client.state.ssh_keys] == ["key-operator"]
    return


def test_same_named_foreign_vpc_is_never_adopted() -> None:
    """
        MYT-425 (D42 P2): vpcs.create hands back a same-named VPC; one
        without this run's label is refused, not adopted.
    """
    client = MockNebiusClient()
    spec = basic_spec()
    client.state.vpcs.append(NebiusVpc(
        id="vpc-operator",
        name=run_vpc_name(network_name="vpc-a", run_id=_RUN_ID),
        parent_id=spec.parent_id, ipv4_cidr_block="10.0.0.0/16",
        status="READY", labels={"team": "ops"}))
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=spec)
    with testbase.raises(ProvisioningOwnershipError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.subnets) == 0
    return


def test_legacy_named_owned_vpc_is_reused() -> None:
    """
        MYT-425 (D42 P1): a VPC applied under the old bare name and carrying
        this run's labels is still this run's: reused, not duplicated.
    """
    client = MockNebiusClient()
    spec = basic_spec()
    client.state.vpcs.append(NebiusVpc(
        id="vpc-legacy", name="vpc-a", parent_id=spec.parent_id,
        ipv4_cidr_block="10.0.0.0/16", status="READY",
        labels={"codecraftai-run-id": _RUN_ID,
                "codecraftai-resource-name": "vpc-a"}))
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=spec)
    result = provisioner.apply(aspects=_aspects())
    assert [vpc.id for vpc in client.state.vpcs] == ["vpc-legacy"]
    assert "vpc-a" in result.skipped
    return


def test_destroy_waits_for_termination_before_deleting_disks() -> None:
    """
        MYT-598: disks are not deleted while the VM terminate operation is
        still running.
    """
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    handles = []
    original_terminate = client.vms.terminate
    original_disk_delete = client.disks.delete

    def terminate(*, vm_id, aspects=None):
        original_terminate(vm_id=vm_id, aspects=aspects)
        rtnval = _Handle(handles)
        return rtnval

    def disk_delete(*, disk_id, aspects=None):
        assert all(h.waited for h in handles), \
            "disk deleted while the instance terminate is still pending"
        rtnval = original_disk_delete(disk_id=disk_id, aspects=aspects)
        return rtnval

    client.vms.terminate = terminate
    client.disks.delete = disk_delete
    provisioner.destroy(aspects=_aspects(confirm=True))
    assert len(handles) == 1
    return


def test_apply_waits_for_the_disk_before_attaching() -> None:
    """
        MYT-598: the disk create operation is waited on before the attach.
    """
    client = MockNebiusClient()
    handles = []
    original_create = client.disks.create
    original_attach = client.disks.attach

    def create(*, spec, aspects=None):
        disk, _ = original_create(spec=spec, aspects=aspects)
        rtnval = (disk, _Handle(handles))
        return rtnval

    def attach(*, disk_id, instance_id, aspects=None):
        assert all(h.waited for h in handles), \
            "disk attached before its create operation finished"
        rtnval = original_attach(disk_id=disk_id, instance_id=instance_id,
                                 aspects=aspects)
        return rtnval

    client.disks.create = create
    client.disks.attach = attach
    NebiusCloudProvisioner(venue=_venue(), client=client,
                           spec=basic_spec()).apply(aspects=_aspects())
    assert len(handles) == 1
    return


def test_destroy_sweeps_then_reports_a_failed_delete() -> None:
    """
        D42 P3: a failing delete no longer aborts destroy; the other
        resources go and the failure is raised at the end.
    """
    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec())
    provisioner.apply(aspects=_aspects())

    def refusing_delete(*, disk_id, aspects=None):
        raise RuntimeError("disk is busy")

    client.disks.delete = refusing_delete
    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))
    assert "disk is busy" in str(caught.exception)
    assert len(client.state.vpcs) == 0
    assert len(client.state.disks) == 1
    return


def test_vpn_join_without_control_plane_creates_nothing() -> None:
    """
        MYT-076 (engine helper): a vpn_join needs a minted auth key; with no
        control plane apply fails before any resource exists instead of
        booting the VM with an empty key.
    """
    from ccai.errors.exceptions import ConfigurationError

    client = MockNebiusClient()
    provisioner = NebiusCloudProvisioner(venue=_venue(), client=client,
                                         spec=basic_spec(with_vpn=True))
    with testbase.raises(ConfigurationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vpcs) == 0
    assert len(client.state.vms) == 0
    return
