"""
    .. module:: test_corrected_api
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Nebius venue tests against the corrected (public-API) client
               surface: instance security groups (MYT-227), SecurityRule
               limits, cloud-init SSH keys, create-time disk and
               filesystem attachment, image families and client aspects.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase

from ccai.interfaces.cloudsharedfilesystem import CloudSharedFilesystem
from ccai.interfaces.sharedfsmountspec import SharedFsMountSpec
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudingressrule import (
    CloudIngressRule
)
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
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
    client_aspects, run_resource_name
)
from ccai.restclient.nebius.aspectsnebius import AspectsNebius
from ccai.restclient.nebius.model.nebiusimage import NebiusImage
from ccai.restclient.nebius.model.nebiusplacementgroup import (
    NebiusPlacementGroup
)
from ccai.restclient.nebius.model.nebiussecuritygroup import (
    NebiusSecurityGroup
)

from ccai.tests.provisioning.venues.nebius._mockclient import (
    MOCK_IMAGE_MIN_DISK_BYTES, MockNebiusClient
)
from ccai.tests.provisioning.venues.nebius._specfactory import (
    basic_spec, gpu_cluster_spec
)


_RUN_ID = "nebrun02"


def _venue() -> CloudVenue:
    rtnval = CloudVenue(name="nebius-test", provider="nebius",
                        account="proj-test", region="eu-north1",
                        credential="nebius-test")
    return rtnval


def _aspects(confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=_RUN_ID, confirm=confirm)
    return rtnval


def _provisioner(spec, client=None):
    client = client if client is not None else MockNebiusClient()
    rtnval = (NebiusCloudProvisioner(venue=_venue(), client=client,
                                     spec=spec), client)
    return rtnval


def _calls(client, name):
    rtnval = [args for call, args in client.state.calls if call == name]
    return rtnval


def _sg_spec():
    """
        basic_spec with the instance attached to its security group.
    """
    spec = basic_spec()
    spec.instances[0].security_groups = ["sg-a"]
    return spec


# ----------------------------------------------------------------------
# MYT-227: instance security groups
# ----------------------------------------------------------------------

def test_instance_security_groups_are_attached_at_launch() -> None:
    """
        MYT-227: validate accepts instance security groups and the launch
        puts the run's group on the instance's network interface.
    """
    provisioner, client = _provisioner(_sg_spec())
    provisioner.validate(aspects=_aspects())
    result = provisioner.apply(aspects=_aspects())

    sg_id = client.state.security_groups[0].id
    assert client.state.vms[0].security_group_ids == [sg_id]
    launch = _calls(client, "vms.launch")[0]["spec"]
    assert launch.security_group_ids == [sg_id]
    instance = [r for r in result.created if r.kind == "instance"][0]
    assert instance.attributes["security_group_ids"] == [sg_id]
    return


def test_reapply_converges_instance_security_groups() -> None:
    """
        MYT-227: a re-apply corrects the interface groups of an existing VM
        once and is a no-op afterwards; removing the groups from the spec
        detaches only the run's groups.
    """
    spec = basic_spec()
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    sg_id = client.state.security_groups[0].id
    vm = client.state.vms[0]
    assert vm.security_group_ids == []

    spec.instances[0].security_groups = ["sg-a"]
    provisioner.apply(aspects=_aspects())
    assert vm.security_group_ids == [sg_id]
    assert len(_calls(client, "vms.set_security_groups")) == 1

    provisioner.apply(aspects=_aspects())
    assert len(_calls(client, "vms.set_security_groups")) == 1

    vm.security_group_ids = [sg_id, "vpcsecuritygroup-operator"]
    spec.instances[0].security_groups = None
    provisioner.apply(aspects=_aspects())
    assert vm.security_group_ids == ["vpcsecuritygroup-operator"]
    assert len(client.state.vms) == 1
    return


def test_unknown_or_foreign_network_instance_group_is_refused() -> None:
    """
        MYT-227: an instance group that is undeclared, or belongs to another
        network than the instance's subnet, fails validate and apply before
        anything is created.
    """
    spec = basic_spec()
    spec.instances[0].security_groups = ["sg-missing"]
    provisioner, client = _provisioner(spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "sg-missing" in str(caught.exception)
    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vpcs) == 0

    from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
    spec = basic_spec()
    spec.networks.append(CloudNetwork(name="vpc-b", cidr="10.1.0.0/16",
                                      region="eu-north1"))
    spec.security_groups.append(CloudSecurityGroup(name="sg-b",
                                                   network="vpc-b"))
    spec.instances[0].security_groups = ["sg-b"]
    provisioner, client = _provisioner(spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "network" in str(caught.exception)
    return


def test_destroy_removes_only_the_run_groups_idempotently() -> None:
    """
        MYT-227: destroy deletes the run's groups and their rules, leaves an
        unlabelled group alone, and a second destroy is a no-op.
    """
    provisioner, client = _provisioner(_sg_spec())
    provisioner.apply(aspects=_aspects())
    vpc_id = client.state.vpcs[0].id
    client.state.security_groups.append(NebiusSecurityGroup(
        id="vpcsecuritygroup-operator", name="ops", vpc_id=vpc_id,
        labels={"team": "ops"}))

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert [g.id for g in client.state.security_groups] == \
        ["vpcsecuritygroup-operator"]
    assert client.state.security_rules == []
    deleted = [c["sg_id"] for c in _calls(client, "security_groups.delete")]
    assert "vpcsecuritygroup-operator" not in deleted

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert len(_calls(client, "security_groups.delete")) == len(deleted)
    return


def test_cross_referencing_groups_lose_their_rules_before_deletion() -> None:
    """
        Rules naming another of the run's groups are created once both
        groups exist, and destroy empties every group's rules before it
        deletes any group.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(
        name="sg-b", network="vpc-a",
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=5432,
                                        to_port=5432, source_sg="sg-a")]))
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    ids = dict((g.name, g.id) for g in client.state.security_groups)
    peer_rules = [r for r in client.state.security_rules
                  if r.security_group_id == ids[run_resource_name(
                      resource_name="sg-b", run_id=_RUN_ID)]]
    assert len(peer_rules) == 1
    assert peer_rules[0].peer_security_group_id == ids[run_resource_name(
        resource_name="sg-a", run_id=_RUN_ID)]
    assert peer_rules[0].ports == [5432]

    client.state.calls.clear()
    provisioner.destroy(aspects=_aspects(confirm=True))
    names = [call for call, _ in client.state.calls
             if call.startswith("security_groups.")]
    first_delete = names.index("security_groups.delete")
    assert names[:first_delete] == ["security_groups.set_rules"] * 2
    return


# ----------------------------------------------------------------------
# SecurityRule limits
# ----------------------------------------------------------------------

def _rule_spec(rule, egress=False):
    spec = basic_spec()
    if egress:
        spec.security_groups[0] = CloudSecurityGroup(
            name="sg-a", network="vpc-a", egress_rules=[rule])
    else:
        spec.security_groups[0] = CloudSecurityGroup(
            name="sg-a", network="vpc-a", ingress_rules=[rule])
    return spec


def test_rules_nebius_cannot_express_fail_validate_and_apply() -> None:
    """
        A port range of more than 8 ports, an ICMPv6 rule, an IPv6 or
        host-bits CIDR and more than 8 CIDRs are reported by validate and
        refused by apply before anything is created (the client would raise
        SemanticError mid-apply).
    """
    cases = [
        (CloudIngressRule(protocol="tcp", from_port=1000, to_port=2000,
                          source_cidrs=["10.0.0.0/8"]), "at most 8"),
        (CloudIngressRule(protocol="icmpv6", from_port=0, to_port=0,
                          source_cidrs=["10.0.0.0/8"]), "icmpv6"),
        (CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                          source_cidrs=["2001:db8::/32"]), "IPv4"),
        (CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                          source_cidrs=["10.0.0.1/8"]), "host"),
        (CloudIngressRule(protocol="tcp", from_port=22, to_port=22,
                          source_cidrs=["10.{}.0.0/16".format(i)
                                        for i in range(9)]), "at most 8"),
        (CloudIngressRule(protocol="icmp", from_port=8, to_port=8,
                          source_cidrs=["10.0.0.0/8"]), "every port"),
        (CloudIngressRule(protocol="all", from_port=80, to_port=80,
                          source_cidrs=["10.0.0.0/8"]), "every port"),
    ]
    for rule, needle in cases:
        provisioner, client = _provisioner(_rule_spec(rule))
        with testbase.raises(NebiusValidationError) as caught:
            provisioner.validate(aspects=_aspects())
        assert needle in str(caught.exception), str(caught.exception)
        with testbase.raises(NebiusValidationError):
            provisioner.apply(aspects=_aspects())
        assert len(client.state.vpcs) == 0
    return


def test_expressible_rules_become_security_rule_resources() -> None:
    """
        An 8-port range becomes the list of its ports; all-ports and ICMP
        rules carry no ports; egress rules use destination fields.
    """
    spec = basic_spec()
    spec.security_groups[0] = CloudSecurityGroup(
        name="sg-a", network="vpc-a",
        ingress_rules=[
            CloudIngressRule(protocol="tcp", from_port=8000, to_port=8007,
                             source_cidrs=["10.0.0.0/16"]),
            CloudIngressRule(protocol="icmp", from_port=0, to_port=0,
                             source_cidrs=["10.0.0.0/16"]),
        ],
        egress_rules=[CloudEgressRule(protocol="all", from_port=0,
                                      to_port=65535,
                                      dest_cidrs=["0.0.0.0/0"])])
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    by_protocol = dict((r.protocol, r) for r in client.state.security_rules)
    assert by_protocol["TCP"].ports == list(range(8000, 8008))
    assert by_protocol["ICMP"].ports is None
    assert by_protocol["ANY"].direction == "EGRESS"
    assert by_protocol["ANY"].cidrs == ["0.0.0.0/0"]
    assert by_protocol["ANY"].ports is None
    return


def test_drifted_rules_are_corrected_once() -> None:
    """
        A re-apply reads the group's SecurityRule resources and calls
        set_rules only when they differ from the spec.
    """
    provisioner, client = _provisioner(basic_spec())
    provisioner.apply(aspects=_aspects())
    client.state.security_rules.clear()

    provisioner.apply(aspects=_aspects())
    assert len(_calls(client, "security_groups.set_rules")) == 1
    assert len(client.state.security_rules) == 1

    provisioner.apply(aspects=_aspects())
    assert len(_calls(client, "security_groups.set_rules")) == 1
    return


def test_subnets_and_groups_get_run_scoped_names() -> None:
    """
        The client finds subnets and groups by name per project, so the
        venue names them per run.
    """
    provisioner, client = _provisioner(basic_spec())
    provisioner.apply(aspects=_aspects())
    assert client.state.subnets[0].name == run_resource_name(
        resource_name="sub-a", run_id=_RUN_ID)
    assert client.state.security_groups[0].name == run_resource_name(
        resource_name="sg-a", run_id=_RUN_ID)
    return


# ----------------------------------------------------------------------
# SSH keys through cloud-init
# ----------------------------------------------------------------------

def test_ssh_key_reaches_the_cloud_init_user_data() -> None:
    """
        Nebius has no SSH-key service: the key pair reaches the VM as
        cloud-config ssh_authorized_keys.
    """
    provisioner, client = _provisioner(basic_spec())
    provisioner.apply(aspects=_aspects())
    user_data = client.state.vms[0].metadata["user-data"]
    assert user_data.startswith("#cloud-config")
    assert "ssh_authorized_keys:" in user_data
    assert "test@host" in user_data
    return


def test_raw_script_with_key_pair_is_wrapped_into_cloud_config() -> None:
    """
        A raw (shebang) user-data script plus a key pair is carried inside
        cloud-config, since the client adds keys only to cloud-config.
    """
    import yaml

    spec = basic_spec()
    spec.instances[0].user_data_script = "#!/usr/bin/env python3\nprint(1)\n"
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    parsed = yaml.safe_load(client.state.vms[0].metadata["user-data"])
    assert parsed["write_files"][0]["content"].startswith("#!/usr/bin/env")
    assert parsed["runcmd"] == [[parsed["write_files"][0]["path"]]]
    assert len(parsed["ssh_authorized_keys"]) == 1
    return


def test_cloud_config_that_sets_keys_conflicts_with_a_key_pair() -> None:
    """
        cloud-config user data that already sets ssh_authorized_keys plus a
        key pair is refused at validate and before apply creates anything.
    """
    spec = basic_spec()
    spec.instances[0].user_data_script = (
        "#cloud-config\nssh_authorized_keys:\n  - ssh-ed25519 AAAA x\n")
    provisioner, client = _provisioner(spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "ssh_authorized_keys" in str(caught.exception)
    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vpcs) == 0
    return


# ----------------------------------------------------------------------
# Shared filesystems: attach to a stopped VM, mount through fstab
# ----------------------------------------------------------------------

def _fs_spec(mount_options=None):
    spec = gpu_cluster_spec()
    spec.shared_filesystems = [CloudSharedFilesystem(
        name="shared-a", kind="VENUE_NATIVE", existing_id="computefs-1",
        mount_targets=[SharedFsMountSpec(filesystem_name="shared-a",
                                         target_instance="gpu-0",
                                         mount_path="/mnt/shared",
                                         mount_options=mount_options)])]
    spec.instances[1].shared_fs_mounts = [SharedFsMountSpec(
        filesystem_name="shared-a", target_instance="gpu-1",
        mount_path="/data", mount_options=mount_options)]
    return spec


def test_new_vms_get_filesystems_at_creation_and_mount_them() -> None:
    """
        Nebius has no mount targets: each target instance is launched with
        the filesystem (NebiusVmSpec.filesystems, mount tag from the name),
        never stopped, and its cloud-init carries the virtiofs fstab line.
        A re-apply attaches nothing.
    """
    provisioner, client = _provisioner(_fs_spec())
    result = provisioner.apply(aspects=_aspects())

    for launch in _calls(client, "vms.launch"):
        assert launch["spec"].filesystems == [
            {"filesystem_id": "computefs-1", "mount_tag": "shared-a"}]
    for vm in client.state.vms:
        assert vm.filesystem_ids == ["computefs-1"]
        assert vm.status == "RUNNING"
    assert _calls(client, "vms.power_off") == []
    assert _calls(client, "vms.attach_filesystem") == []
    by_name = dict((vm.name, vm) for vm in client.state.vms)
    assert "shared-a /mnt/shared virtiofs rw,nofail 0 0" in \
        by_name["gpu-0"].metadata["user-data"]
    assert "shared-a /data virtiofs rw,nofail 0 0" in \
        by_name["gpu-1"].metadata["user-data"]
    fs = [r for r in result.created if r.kind == "shared_filesystem"][0]
    assert sorted(fs.attributes["attached_to"]) == ["gpu-0", "gpu-1"]

    client.state.calls.clear()
    provisioner.apply(aspects=_aspects())
    assert _calls(client, "vms.attach_filesystem") == []
    assert _calls(client, "vms.launch") == []
    return


def test_read_only_or_dangling_mounts_are_refused() -> None:
    """
        Nebius attaches filesystems READ_WRITE only, and a mount must name a
        declared instance or subnet.
    """
    provisioner, client = _provisioner(_fs_spec(mount_options=["ro"]))
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "READ_WRITE" in str(caught.exception)
    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vms) == 0

    spec = _fs_spec()
    spec.shared_filesystems[0].mount_targets[0].target_instance = "gpu-9"
    provisioner, client = _provisioner(spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "gpu-9" in str(caught.exception)
    return


def test_existing_vm_lacking_a_filesystem_needs_the_explicit_opt_in() -> None:
    """
        An existing VM can get a filesystem only while stopped: plan shows
        the change, apply refuses it before changing anything unless
        NebiusSpec.stop_vms_to_attach_filesystems is set, and then the
        client's stop_if_running=True does stop, attach, start.
    """
    from ccai.provisioning.model.cloud.plannedactionintent import (
        PlannedActionIntent
    )

    spec = gpu_cluster_spec()
    spec.shared_filesystems = []
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())

    full = _fs_spec()
    provisioner, _ = _provisioner(full, client=client)
    plan = provisioner.plan(aspects=_aspects())
    updates = [a for a in plan.actions
               if a.intent == PlannedActionIntent.UPDATE.value]
    assert sorted(a.resource_name for a in updates) == ["gpu-0", "gpu-1"]
    assert updates[0].diff["attach_filesystems"] == ["shared-a"]

    client.state.calls.clear()
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.apply(aspects=_aspects(confirm=True))
    assert "stop_vms_to_attach_filesystems" in str(caught.exception)
    assert client.state.calls == []
    assert all(vm.filesystem_ids == [] for vm in client.state.vms)

    full.stop_vms_to_attach_filesystems = True
    provisioner.apply(aspects=_aspects(confirm=True))
    attaches = _calls(client, "vms.attach_filesystem")
    assert len(attaches) == 2
    assert all(a["stop_if_running"] is True for a in attaches)
    assert len(_calls(client, "vms.power_off")) == 2
    for vm in client.state.vms:
        assert vm.filesystem_ids == ["computefs-1"]
        assert vm.status == "RUNNING"
    return


def test_names_used_twice_are_refused() -> None:
    """
        Nebius subnet and security-group names are unique per project, so a
        neutral name used twice (even in two networks) is refused.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(name="sg-a",
                                                   network="vpc-a"))
    provisioner, client = _provisioner(spec)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.validate(aspects=_aspects())
    assert "unique per project" in str(caught.exception)
    with testbase.raises(NebiusValidationError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vpcs) == 0
    return


# ----------------------------------------------------------------------
# Images, disks, GPU clusters, public IP
# ----------------------------------------------------------------------

def test_images_are_resolved_by_family() -> None:
    """
        CPU instances boot the driverless family, GPU instances the CUDA
        family; the launch uses the resolved image id and its minimum disk
        size.
    """
    provisioner, client = _provisioner(basic_spec())
    provisioner.apply(aspects=_aspects())
    launch = _calls(client, "vms.launch")[0]["spec"]
    image = client.state.images[0]
    assert image.family == "ubuntu22.04-driverless"
    assert launch.image_id == image.id
    assert launch.boot_disk_size_bytes == MOCK_IMAGE_MIN_DISK_BYTES

    provisioner, client = _provisioner(gpu_cluster_spec())
    provisioner.apply(aspects=_aspects())
    families = [c["family"] for c in
                _calls(client, "images.get_latest_by_family")]
    assert families == ["ubuntu22.04-cuda12"]
    return


def test_image_architecture_mismatch_creates_nothing() -> None:
    """
        An image of another CPU architecture fails before any resource is
        created.
    """
    client = MockNebiusClient()
    client.state.images.append(NebiusImage(
        id="computeimage-arm", family="ubuntu22.04-driverless",
        architecture="ARM64", min_disk_size_bytes=MOCK_IMAGE_MIN_DISK_BYTES))
    provisioner, _ = _provisioner(basic_spec(), client=client)
    with testbase.raises(NebiusValidationError) as caught:
        provisioner.apply(aspects=_aspects())
    assert "ARM64" in str(caught.exception)
    assert len(client.state.vpcs) == 0
    return


def test_disks_are_sized_in_gib_attached_at_launch_and_repaired() -> None:
    """
        Volume sizes are GiB (whole 4 KiB blocks); the disk is created first
        and given to the VM in the launch request; a disk an existing VM does
        not list is attached on re-apply (allowed while running), once.
    """
    provisioner, client = _provisioner(basic_spec())
    provisioner.apply(aspects=_aspects())
    disk = client.state.disks[0]
    assert disk.size_bytes == 100 * 1024 ** 3
    assert disk.type == "NETWORK_SSD"
    assert _calls(client, "vms.launch")[0]["spec"].secondary_disk_ids == \
        [disk.id]
    vm = client.state.vms[0]
    assert vm.secondary_disk_ids == [disk.id]
    assert _calls(client, "vms.attach_disk") == []

    vm.secondary_disk_ids = []
    provisioner.apply(aspects=_aspects())
    assert vm.secondary_disk_ids == [disk.id]
    assert len(_calls(client, "vms.attach_disk")) == 1
    provisioner.apply(aspects=_aspects())
    assert len(_calls(client, "vms.attach_disk")) == 1
    return


def test_gpu_cluster_gets_the_fabric_and_refuses_a_foreign_cluster() -> None:
    """
        NebiusSpec.infiniband_fabric reaches GpuClusterSpec; a same-named
        cluster without the run's label is refused.
    """
    spec = gpu_cluster_spec()
    spec.infiniband_fabric = "fabric-3"
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    assert client.state.placement_groups[0].infiniband_fabric == "fabric-3"

    client = MockNebiusClient()
    client.state.placement_groups.append(NebiusPlacementGroup(
        id="computegpucluster-ops", name="{}-train-cluster".format(_RUN_ID),
        parent_id="proj-test", labels={"team": "ops"}))
    provisioner, _ = _provisioner(gpu_cluster_spec(), client=client)
    with testbase.raises(ProvisioningOwnershipError):
        provisioner.apply(aspects=_aspects())
    assert len(client.state.vms) == 0
    return


def test_public_ip_is_requested() -> None:
    """
        CloudInstance.public_ip asks for a public address on the interface.
    """
    spec = basic_spec()
    spec.instances[0].public_ip = True
    provisioner, client = _provisioner(spec)
    provisioner.apply(aspects=_aspects())
    assert _calls(client, "vms.launch")[0]["spec"].public_ip is True
    return


def test_client_aspects_are_never_provisioning_aspects() -> None:
    """
        ProvisioningAspects carry no REST fields: the client gets its own
        defaults (None) or an AspectsNebius passed directly or as
        runner_aspects.
    """
    rest = AspectsNebius()
    assert client_aspects(aspects=_aspects()) is None
    assert client_aspects(aspects=None) is None
    assert client_aspects(aspects=rest) is rest
    assert client_aspects(aspects={"runner_aspects": rest}) is rest
    holder = _aspects()
    holder.runner_aspects = rest
    assert client_aspects(aspects=holder) is rest
    return
