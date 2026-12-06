"""
    .. module:: test_ownership_and_policies
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for Nutanix run-scoped names (MYT-088),
               in-place resize (MYT-166) and Flow policy translation
               (MYT-279).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from types import SimpleNamespace

from ccai import testbase

from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.venues.nutanix.nutanixcloudprovisioner import (
    NutanixCloudProvisioner
)
from ccai.provisioning.venues.nutanix.ntxapplystages import NtxApplyStages
from ccai.provisioning.venues.nutanix.ntxerrors import NtxValidationError
from ccai.provisioning.venues.nutanix.ntxnaming import (
    RUN_ID_CATEGORY, legacy_resource_name_for, resource_name_for,
    sg_category_key
)
from ccai.restclient.nutanix.model.nutanixvm import NutanixVm

from ccai.tests.provisioning.venues.nutanix._mockclient import (
    MockNutanixClient
)
from ccai.tests.provisioning.venues.nutanix._specfactory import (
    basic_spec, make_config, resized_spec
)


_RUN_ID = "testrun01"


def _provisioner(*, venue, spec, client):
    """
        Build a NutanixCloudProvisioner over a mock client.
    """
    rtnval = NutanixCloudProvisioner(venue=venue, client=client,
                                     config=make_config(), spec=spec)
    return rtnval


def test_default_run_ids_do_not_collide() -> None:
    """
        MYT-088: venues 'lab-a' and 'lab-b' (default run ids) do not share
        entity names.
    """
    assert resource_name_for(spec_name="data", run_id="nutanix-lab-a") != \
        resource_name_for(spec_name="data", run_id="nutanix-lab-b")
    return


def test_destroy_keeps_a_same_prefix_runs_vm(venue, confirm_aspects) -> None:
    """
        MYT-088: a VM named like this run's legacy name but categorised for
        another run survives destroy; this run's VM goes.
    """
    client = MockNutanixClient()
    _provisioner(venue=venue, spec=basic_spec(),
                 client=client).apply(aspects=confirm_aspects)
    foreign_name = legacy_resource_name_for(spec_name="node", run_id=_RUN_ID)
    client.vms_state[foreign_name] = NutanixVm(
        uuid="vm-foreign", name=foreign_name, spec_version=1,
        power_state="ON", num_vcpus=2, memory_mib=4096,
        cluster_uuid="c", ip_addresses=[],
        raw={"metadata": {"uuid": "vm-foreign", "categories_mapping": {
            RUN_ID_CATEGORY: ["testrun01-other"]}}, "spec": {}})

    _provisioner(venue=venue, spec=basic_spec(),
                 client=client).destroy(aspects=confirm_aspects)
    assert list(client.vms_state) == [foreign_name]
    return


def test_resize_keeps_the_vm_nics_and_disks(venue, confirm_aspects) -> None:
    """
        MYT-166: the in-place resize starts from the live intent spec, so
        the VM keeps its NICs and disks; only CPU / memory change.
    """
    client = MockNutanixClient()
    _provisioner(venue=venue, spec=basic_spec(),
                 client=client).apply(aspects=confirm_aspects)
    vm = client.vms_state[resource_name_for(spec_name="node",
                                            run_id=_RUN_ID)]
    resources = vm.raw["spec"].setdefault("resources", {})
    resources["nic_list"] = [{"subnet_reference": {"uuid": "subnet-1"}}]
    resources["disk_list"] = [{"uuid": "disk-1"}]

    _provisioner(venue=venue, spec=resized_spec(size="large"),
                 client=client).apply(aspects=confirm_aspects)

    sent = client.last_put_payload["spec"]["resources"]
    assert sent["nic_list"] == [{"subnet_reference": {"uuid": "subnet-1"}}]
    assert sent["disk_list"] == [{"uuid": "disk-1"}]
    assert sent["num_sockets"] == 4
    return


def test_source_sg_rule_is_not_widened_to_anywhere() -> None:
    """
        MYT-279: a source_sg-only rule never becomes 0.0.0.0/0.
    """
    rule = CloudIngressRule(protocol="tcp", from_port=5432, to_port=5432,
                            source_sg="app")
    sg = SimpleNamespace(name="db", ingress_rules=[rule], egress_rules=[])
    resources = NtxApplyStages._security_policy_resources(sg=sg)
    inbound = resources["app_rule"]["inbound_allow_list"]
    for item in inbound:
        assert item.get("ip_subnet", {}).get("ip") != "0.0.0.0", item
    return


def test_policy_targets_the_groups_vms() -> None:
    """
        MYT-279: the app_rule names the VMs it protects through the group's
        run-scoped Category.
    """
    rule = CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                            source_cidrs=["10.0.0.0/8"])
    sg = SimpleNamespace(name="ssh", ingress_rules=[rule], egress_rules=[])
    resources = NtxApplyStages._security_policy_resources(sg=sg,
                                                          run_id=_RUN_ID)
    target = resources["app_rule"]["target_group"]
    key = sg_category_key(sg_name="ssh", run_id=_RUN_ID)
    assert target["filter"]["params"] == {key: ["member"]}
    return


def test_icmp_and_egress_rules_are_translated() -> None:
    """
        MYT-279: ICMP is sent as ICMP (not a TCP port range) and declared
        egress rules replace the allow-all egress.
    """
    icmp = CloudIngressRule(protocol="icmp", from_port=0, to_port=0,
                            source_cidrs=["10.0.0.0/8"])
    egress = CloudEgressRule(protocol="tcp", from_port=443, to_port=443,
                             dest_cidrs=["192.0.2.0/24"])
    sg = SimpleNamespace(name="web", ingress_rules=[icmp],
                         egress_rules=[egress])
    app_rule = NtxApplyStages._security_policy_resources(
        sg=sg)["app_rule"]
    assert app_rule["inbound_allow_list"][0]["protocol"] == "ICMP"
    assert "tcp_port_range_list" not in app_rule["inbound_allow_list"][0]
    assert app_rule["outbound_allow_list"] == [{
        "ip_subnet": {"ip": "192.0.2.0", "prefix_length": 24},
        "protocol": "TCP",
        "tcp_port_range_list": [{"start_port": 443, "end_port": 443}],
    }]
    return


def test_validate_rejects_a_source_sg_rule(venue, aspects) -> None:
    """
        MYT-279 (D42 P4): a source_sg peer cannot be expressed; validate
        refuses it.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(
        name="db", network=spec.networks[0].name,
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=5432,
                                        to_port=5432, source_sg="app")]))
    provisioner = _provisioner(venue=venue, spec=spec,
                               client=MockNutanixClient())
    with testbase.raises(NtxValidationError) as caught:
        provisioner.validate(aspects=aspects)
    assert "source_sg" in str(caught.exception)
    return


def test_vm_carries_its_security_group_category(venue, aspects) -> None:
    """
        MYT-279: a VM listing a security group carries the Category the
        group's policy targets.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(
        name="ssh", network=spec.networks[0].name,
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=22,
                                        to_port=22,
                                        source_cidrs=["10.0.0.0/8"])]))
    spec.instances[0].security_groups = ["ssh"]
    client = MockNutanixClient()
    _provisioner(venue=venue, spec=spec, client=client).apply(aspects=aspects)

    vm = client.vms_state[resource_name_for(spec_name="node",
                                            run_id=_RUN_ID)]
    mapping = vm.raw["metadata"]["categories_mapping"]
    assert mapping[sg_category_key(sg_name="ssh", run_id=_RUN_ID)] == \
        ["member"]
    return
