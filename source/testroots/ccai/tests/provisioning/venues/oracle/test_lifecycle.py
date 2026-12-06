"""
    .. module:: test_lifecycle
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: End-to-end validate/plan/apply/destroy tests against the
               in-memory ``oci`` SDK fakes.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import base64


from ccai.interfaces.schemasemanticerror import SchemaSemanticError

from ccai.interfaces.cloudacceleratorspec import (
    CloudAcceleratorSpec
)
from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.interfaces.cloudsharedfilesystem import (
    CloudSharedFilesystem
)
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.venues.oracle.ocierrors import OciValidationError
from ccai.provisioning.venues.oracle.oraclecloudprovisioner import (
    OracleCloudProvisioner
)

from ccai.restclient.oracle.ocierror import ServiceError

from ccai.tests.provisioning.venues.oracle._ocifakes import install_fakes
from ccai.tests.provisioning.venues.oracle._specfactory import basic_spec, rdma_spec


def _new_provisioner(*, venue, credential, region_config, spec,
                     vpn_control_plane=None):
    """
        Helper: build a provisioner and install the OCI SDK fakes.
    """
    provisioner = OracleCloudProvisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec, vpn_control_plane=vpn_control_plane,
    )
    fakes = install_fakes(provisioner=provisioner)
    rtnval = (provisioner, fakes)
    return rtnval


def test_plan_then_apply_creates_resources(venue, credential, region_config,
                                           aspects) -> None:
    """
        First plan reports CREATEs; apply produces matching resources.
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )

    plan = provisioner.plan(aspects=aspects)
    intents = [a.intent for a in plan.actions]
    assert PlannedActionIntent.CREATE.value in intents

    result = provisioner.apply(aspects=aspects)
    kinds = {r.kind for r in result.created}
    assert {"network", "subnet", "security_group", "instance",
            "volume", "bucket"}.issubset(kinds)
    return


def test_apply_idempotent(venue, credential, region_config,
                          aspects) -> None:
    """
        Re-applying produces only SKIPs and no new created resources.
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    second = provisioner.apply(aspects=aspects)

    skipped_names = set(second.skipped)
    assert "vcn-a" in skipped_names
    assert "sub-a" in skipped_names
    assert "sl-a" in skipped_names
    assert "inst-a" in skipped_names
    assert "vol-a" in skipped_names
    assert "bkt-a" in skipped_names

    plan = provisioner.plan(aspects=aspects)
    create_actions = [a for a in plan.actions
                      if a.intent == PlannedActionIntent.CREATE.value
                      and a.resource_kind not in ("dns",)]
    assert len(create_actions) == 0
    return


def test_apply_with_vpn_join_injects_user_data(venue, credential,
                                               region_config,
                                               aspects) -> None:
    """
        Instances with vpn_join carry base64-encoded cloud-init user-data
        in metadata["user_data"] containing the tailscale bring-up reference.
        (A vpn_join needs a control plane to mint its key since MYT-076.)
    """
    spec = basic_spec(with_vpn=True)
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec, vpn_control_plane=_RecordingVPN(),
    )
    provisioner.apply(aspects=aspects)

    compute = fakes["compute"]
    found = False
    for instance in compute.instances:
        metadata = instance.metadata
        value = metadata.get("user_data", "")
        if value is None or len(value) == 0:
            continue
        decoded = base64.b64decode(value).decode("utf-8")
        if "tailscale" in decoded and "bringup" in decoded:
            found = True
    assert found is True
    return


def test_destroy_requires_confirm(venue, credential, region_config,
                                  aspects) -> None:
    """
        destroy without aspects.confirm=True raises.
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    with testbase.raises(SchemaSemanticError):
        provisioner.destroy(aspects=aspects)
    return


def test_destroy_tears_down_instances_before_cluster_network(
        venue, credential, region_config, aspects, confirm_aspects) -> None:
    """
        Teardown ordering: RDMA instances sit on the cluster network, so
        destroy must terminate the compute instances before tearing down
        the RDMA cluster network they belong to.  (apply refuses OCI_RDMA
        since MYT-167; the ordering still matters for cluster networks left
        by earlier releases.)
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)

    call_order = []

    original_compute_destroy = provisioner._compute_mgr.destroy
    original_cluster_destroy = provisioner._cluster_mgr.destroy

    def _spy_compute_destroy(*, run_id, aspects, **kwargs):
        call_order.append("instances")
        rtnval = original_compute_destroy(run_id=run_id, aspects=aspects,
                                          **kwargs)
        return rtnval

    def _spy_cluster_destroy(*, run_id, aspects, **kwargs):
        call_order.append("cluster_network")
        rtnval = original_cluster_destroy(run_id=run_id, aspects=aspects,
                                          **kwargs)
        return rtnval

    provisioner._compute_mgr.destroy = _spy_compute_destroy
    provisioner._cluster_mgr.destroy = _spy_cluster_destroy

    provisioner.destroy(aspects=confirm_aspects)

    assert "instances" in call_order
    assert "cluster_network" in call_order
    instances_idx = call_order.index("instances")
    cluster_idx = call_order.index("cluster_network")
    assert instances_idx < cluster_idx
    return


def test_destroy_reverses_apply(venue, credential, region_config, aspects,
                                confirm_aspects) -> None:
    """
        After destroy, the inventory comes back empty.
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    inventory_before = provisioner.inventory(aspects=aspects)
    assert len(inventory_before) > 0

    provisioner.destroy(aspects=confirm_aspects)

    inventory_after = provisioner.inventory(aspects=aspects)
    assert len(inventory_after) == 0
    return


def test_gpu_shape_resolution(venue, credential, region_config,
                              aspects) -> None:
    """
        H100_SXM resolves to ``BM.GPU.H100.8`` and lands as the launched
        instance's shape.
    """
    accel = CloudAcceleratorSpec(kind="GPU", model="H100_SXM", count=8,
                                 interconnect="NVSWITCH", memory_gb=80)
    spec = basic_spec(instance_size="BM.GPU.H100.8", accelerators=[accel])
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    result = provisioner.apply(aspects=aspects)
    inst_resource = None
    for resource in result.created:
        if resource.kind == "instance":
            inst_resource = resource
    assert inst_resource is not None
    assert inst_resource.attributes.get("shape", "") == "BM.GPU.H100.8"
    return


def test_rdma_group_is_refused_before_anything_is_created(
        venue, credential, region_config, aspects) -> None:
    """
        MYT-167 (D42): an OCI_RDMA group is refused by apply until
        restclient-oracle offers Compute Clusters; the cluster-network route
        launched every member twice.  Nothing is created.
    """
    spec = rdma_spec(member_count=3)
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    with testbase.raises(OciValidationError) as caught:
        provisioner.apply(aspects=aspects)

    assert "Compute Clusters" in str(caught.exception)
    assert len(fakes["compute_management"].cluster_networks) == 0
    assert len(fakes["compute"].instances) == 0
    assert len(fakes["virtual_network"].vcns) == 0
    return


def test_preemptible_instance_config(venue, credential, region_config,
                                     aspects) -> None:
    """
        PreemptionPolicy.REACQUIRE attaches a preemptible-instance config.
    """
    spec = basic_spec(preemption=PreemptionPolicy.REACQUIRE)
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    compute = fakes["compute"]
    assert len(compute.instances) == 1
    assert compute.instances[0].preemptible_instance_config is not None
    return


def test_preemption_policy_fail_is_on_demand(venue, credential,
                                             region_config,
                                             aspects) -> None:
    """
        PreemptionPolicy.FAIL produces a non-preemptible instance.
    """
    spec = basic_spec(preemption=PreemptionPolicy.FAIL)
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    compute = fakes["compute"]
    assert compute.instances[0].preemptible_instance_config is None
    return


def test_ssh_key_injected_into_metadata(venue, credential, region_config,
                                        aspects) -> None:
    """
        The CloudKeyPair public key lands in metadata["ssh_authorized_keys"].
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    compute = fakes["compute"]
    metadata = compute.instances[0].metadata
    assert "ssh_authorized_keys" in metadata
    assert metadata["ssh_authorized_keys"].startswith("ssh-rsa")
    return


def test_apply_dns_record_upserts(venue, credential, region_config,
                                  aspects) -> None:
    """
        A CloudDnsRecord is upserted as an OCI DNS RRSet.
    """
    spec = basic_spec()
    spec.dns_records = [CloudDnsRecord(
        zone="example.com", name="host.example.com", record_type="A",
        values=["10.0.1.5"], ttl_seconds=300,
    )]
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    dns = fakes["dns"]
    assert len(dns.rrsets) == 1
    return


def test_shared_fs_lustre_attach(venue, credential, region_config,
                                 aspects) -> None:
    """
        kind=LUSTRE with existing_id attaches a managed Lustre filesystem.
    """
    spec = basic_spec()
    spec.shared_filesystems = [CloudSharedFilesystem(
        name="lustre1", kind="LUSTRE",
        existing_id="ocid1.filesystem.oc1..managedlustre",
    )]
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    result = provisioner.apply(aspects=aspects)
    fs_resources = [r for r in result.created
                    if r.kind == "shared_filesystem"]
    assert len(fs_resources) == 1
    assert fs_resources[0].attributes.get("existing_id", "") == (
        "ocid1.filesystem.oc1..managedlustre"
    )
    return


class _MissingFileStorageClient:
    """
        A FileStorageClient double that answers the way OCI does for a file
        system id that does not resolve.
    """

    def get_file_system(self, *, file_system_id: str) -> None:
        """Refuse the lookup with OCI's not-found answer."""
        raise ServiceError("The OCI request failed.", status=404,
                           code="NotAuthorizedOrNotFound",
                           message="file system not found")


def test_shared_fs_attach_unknown_existing_id_propagates(venue, credential,
                                                         region_config,
                                                         aspects) -> None:
    """
        A failure looking up the existing_id file system reaches the caller
        instead of attaching an id that does not resolve.
    """
    spec = basic_spec()
    spec.shared_filesystems = [CloudSharedFilesystem(
        name="lustre1", kind="LUSTRE",
        existing_id="ocid1.filesystem.oc1..missing",
    )]
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner._session_factory.register_client(
        service_name="file_storage", client=_MissingFileStorageClient())

    with testbase.raises(ServiceError) as caught:
        provisioner.apply(aspects=aspects)

    assert caught.exception.code == "NotAuthorizedOrNotFound"
    return


class _RecordingVPN:
    """
        Minimal mock IVPNControlPlane recording delete_device calls.
    """

    def __init__(self) -> None:
        """
            Construct the recorder.
        """
        self.deleted_ids: list = []
        self.minted_authkey: str = "tskey-test"
        return

    def mint_authkey(self, *, reusable, ephemeral, tags, ttl_seconds,
                     aspects=None):
        """
            Hand out the fixed test auth key (IVPNControlPlane.mint_authkey).

            :returns: The auth key.
        """
        rtnval = self.minted_authkey
        return rtnval

    def delete_device(self, *, device_id: str, aspects) -> None:
        """
            Record the deletion.
        """
        self.deleted_ids.append(device_id)
        return


def test_destroy_calls_vpn_delete_device(venue, credential, region_config,
                                         aspects, confirm_aspects) -> None:
    """
        When vpn_join was set and a device id was recorded, destroy invokes
        the control-plane delete_device.
    """
    spec = basic_spec(with_vpn=True)
    vpn = _RecordingVPN()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec, vpn_control_plane=vpn,
    )
    provisioner.apply(aspects=aspects)
    provisioner.record_vpn_device(instance_name="inst-a",
                                  device_id="device-abc")

    provisioner.destroy(aspects=confirm_aspects)

    assert "device-abc" in vpn.deleted_ids
    return


def test_inventory_lists_owned_resources(venue, credential, region_config,
                                         aspects) -> None:
    """
        Inventory enumerates run-id-tagged resources.
    """
    spec = basic_spec()
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    provisioner.apply(aspects=aspects)
    inventory = provisioner.inventory(aspects=aspects)
    kinds = {r.kind for r in inventory}
    assert {"network", "subnet", "security_group", "instance",
            "volume", "bucket"}.issubset(kinds)
    return
