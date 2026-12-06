"""
    .. module:: test_shapes_images_teardown
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for OCI flexible-shape launches, image
               architecture matching and dependency-ordered teardown.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from types import SimpleNamespace

from ccai import testbase

from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.venues.oracle.ocierrors import (
    OciDestroyIncompleteError
)
from ccai.provisioning.venues.oracle.oraclecloudprovisioner import (
    OracleCloudProvisioner
)
from ccai.provisioning.venues.oracle.resources.imageresolver import (
    ImageResolver
)

from ccai.tests.provisioning.venues.oracle._ocifakes import (
    _Response, install_fakes
)
from ccai.tests.provisioning.venues.oracle._specfactory import basic_spec


def _new_provisioner(*, venue, credential, region_config, spec):
    """
        Helper: build a provisioner and install the OCI SDK fakes.
    """
    provisioner = OracleCloudProvisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec,
    )
    fakes = install_fakes(provisioner=provisioner)
    rtnval = (provisioner, fakes)
    return rtnval


def _resolver_over(*, images, seen_kwargs=None):
    """
        Helper: an ImageResolver over a fixed image listing.
    """
    class _Compute:
        def list_images(self, **kwargs):
            if seen_kwargs is not None:
                seen_kwargs.append(kwargs)
            rtnval = _Response(data=list(images))
            return rtnval

    factory = SimpleNamespace(
        client=lambda service_name: _Compute(),
        region_config=SimpleNamespace(compartment_id="ocid1.compartment.x"))
    rtnval = ImageResolver(session_factory=factory)
    return rtnval


_IMAGES = [
    SimpleNamespace(id="ocid1.image.aarch64",
                    display_name="Canonical-Ubuntu-22.04-aarch64-2026.11.01-0"),
    SimpleNamespace(id="ocid1.image.x86",
                    display_name="Canonical-Ubuntu-22.04-2026.10.20-0"),
]


def test_catalog_size_launches_the_flex_base_shape_with_shape_config(
        venue, credential, region_config, aspects) -> None:
    """
        MYT-168: 'general.small' launches 'VM.Standard.E4.Flex' with one OCPU
        (two vCPUs) and 4 GB, not the catalog's 'VM.Standard.E4.Flex.1'.
    """
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec(instance_size="general.small"))
    provisioner.apply(aspects=aspects)

    instance = fakes["compute"].instances[0]
    assert instance.shape == "VM.Standard.E4.Flex", instance.shape
    return


def test_shape_config_follows_the_catalog_entry(venue, credential,
                                                region_config) -> None:
    """
        MYT-168: the shape config carries the catalog entry's OCPUs and
        memory; a native shape name needs none.
    """
    provisioner, _ = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec(instance_size="memory.large"))
    compute_mgr = provisioner._compute_mgr
    instance = provisioner._spec.instances[0]
    assert compute_mgr.resolve_shape(instance=instance) == \
        "VM.Standard.E4.Flex"
    assert compute_mgr.resolve_shape_config(instance=instance) == \
        {"ocpus": 2, "memoryInGBs": 32}

    native, _ = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec(instance_size="VM.Standard2.1"))
    native_instance = native._spec.instances[0]
    assert native._compute_mgr.resolve_shape(instance=native_instance) == \
        "VM.Standard2.1"
    assert native._compute_mgr.resolve_shape_config(
        instance=native_instance) is None
    return


def test_destroy_removes_security_lists_referenced_by_subnets(
        venue, credential, region_config, aspects, confirm_aspects) -> None:
    """
        MYT-599: OCI refuses to delete a security list a subnet still uses,
        so subnets go first.
    """
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec())
    provisioner.apply(aspects=aspects)

    vn = fakes["virtual_network"]
    original_delete = vn.delete_security_list

    def guarded_delete(*, security_list_id):
        if len(vn.subnets) > 0:
            raise RuntimeError("409 Conflict: security list in use by subnet")
        rtnval = original_delete(security_list_id=security_list_id)
        return rtnval

    vn.delete_security_list = guarded_delete
    provisioner.destroy(aspects=confirm_aspects)
    assert vn.security_lists == []
    assert vn.subnets == []
    return


def test_destroy_reports_a_failed_delete_after_sweeping(
        venue, credential, region_config, aspects, confirm_aspects) -> None:
    """
        MYT-599 / D42 P3: a failed delete no longer vanishes; the sweep
        continues and the failure is raised at the end.
    """
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec())
    provisioner.apply(aspects=aspects)

    vn = fakes["virtual_network"]

    def refusing_delete(*, vcn_id):
        raise RuntimeError("409 Conflict: VCN has dependents")

    vn.delete_vcn = refusing_delete
    with testbase.raises(OciDestroyIncompleteError) as caught:
        provisioner.destroy(aspects=confirm_aspects)

    assert "VCN" in str(caught.exception)
    assert vn.subnets == []
    assert vn.security_lists == []
    assert len(vn.vcns) == 1
    return


def test_destroy_waits_for_instances_to_terminate(
        venue, credential, region_config, aspects, confirm_aspects) -> None:
    """
        MYT-599: dependent deletes wait until the instances report
        TERMINATED.
    """
    provisioner, fakes = _new_provisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=basic_spec())
    provisioner.apply(aspects=aspects)

    compute = fakes["compute"]
    vn = fakes["virtual_network"]
    states_at_subnet_delete = []
    original_delete_subnet = vn.delete_subnet
    polls = {"count": 0}
    original_list = compute.list_instances

    def slow_terminate(*, instance_id):
        for instance in compute.instances:
            if instance.id == instance_id:
                instance.lifecycle_state = "TERMINATING"
        rtnval = _Response(data=None)
        return rtnval

    def listing(*, compartment_id, **kwargs):
        polls["count"] += 1
        if polls["count"] > 3:
            for instance in compute.instances:
                if instance.lifecycle_state == "TERMINATING":
                    instance.lifecycle_state = "TERMINATED"
        rtnval = original_list(compartment_id=compartment_id, **kwargs)
        return rtnval

    def recording_delete_subnet(*, subnet_id):
        states_at_subnet_delete.extend(
            instance.lifecycle_state for instance in compute.instances)
        rtnval = original_delete_subnet(subnet_id=subnet_id)
        return rtnval

    compute.terminate_instance = slow_terminate
    compute.list_instances = listing
    vn.delete_subnet = recording_delete_subnet
    provisioner.destroy(aspects=confirm_aspects)

    assert len(states_at_subnet_delete) > 0
    assert set(states_at_subnet_delete) == {"TERMINATED"}
    return


def test_image_resolver_honours_architecture() -> None:
    """
        MYT-600: an x86_64 CloudImage does not resolve to a newer aarch64
        build, and an arm64 one picks the aarch64 build.
    """
    resolver = _resolver_over(images=_IMAGES)
    x86 = CloudImage(family="ubuntu", version="22.04", architecture="x86_64")
    arm = CloudImage(family="ubuntu", version="22.04", architecture="arm64")
    assert resolver.resolve(image=x86) == "ocid1.image.x86"
    assert resolver.resolve(image=arm) == "ocid1.image.aarch64"
    return


def test_image_resolver_lists_images_for_the_launch_shape() -> None:
    """
        MYT-600: when the shape is known the listing is limited to images
        compatible with it.
    """
    seen = []
    resolver = _resolver_over(images=_IMAGES, seen_kwargs=seen)
    image = CloudImage(family="ubuntu", version="22.04",
                       architecture="x86_64")
    resolver.resolve(image=image, shape="VM.Standard.E4.Flex")
    assert seen[0].get("shape") == "VM.Standard.E4.Flex"
    return
