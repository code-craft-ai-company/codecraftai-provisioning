"""
    .. module:: test_run_ownership
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for Lambda Labs run-scoped instance names and
               legacy-name ownership (MYT-083, D42 P1).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai.provisioning.venues.lambdalabs.lambdalabscloudprovisioner import (
    LambdalabsCloudProvisioner
)
from ccai.provisioning.venues.lambdalabs.llnaming import (
    instance_name_for, legacy_instance_name_for
)
from ccai.provisioning.venues.lambdalabs.llsidecartag import LlSidecarTag
from ccai.restclient.lambdalabs.model.lambdalabsinstance import (
    LambdalabsInstance
)

from ccai.tests.provisioning.venues.lambdalabs._mockclient import (
    MockLambdalabsClient
)
from ccai.tests.provisioning.venues.lambdalabs._specfactory import basic_spec


_RUN_ID = "testrun01"


def _seed(*, client, identifier, name):
    """
        Put a live instance straight into the mock client.
    """
    client._instances[identifier] = LambdalabsInstance(
        identifier=identifier, name=name, status="active",
        region="us-east-1", instance_type_name="gpu_1x_h100_pcie",
        ip="203.0.113.250", ssh_key_names=[], file_system_names=[])
    return


def test_default_run_ids_do_not_collide() -> None:
    """
        MYT-083: venues 'train-a' and 'train-b' (default run ids) and run
        ids sharing their first eight characters get different names.
    """
    assert instance_name_for(spec_name="node0",
                             run_id="lambdalabs-train-a") != \
        instance_name_for(spec_name="node0", run_id="lambdalabs-train-b")
    assert instance_name_for(spec_name="node0",
                             run_id="training-run-17") != \
        instance_name_for(spec_name="node0", run_id="training-run-18")
    return


def test_destroy_keeps_another_runs_instance_sharing_the_prefix(
        venue, credential, aspects, confirm_aspects, tmp_path) -> None:
    """
        MYT-083: a run never destroys a same-prefix run's instance, with or
        without its spec.
    """
    client = MockLambdalabsClient()
    foreign_name = legacy_instance_name_for(spec_name="trainer",
                                            run_id="testrun01-other")
    _seed(client=client, identifier="i-foreign", name=foreign_name)

    for spec in (basic_spec(), None):
        provisioner = LambdalabsCloudProvisioner(
            venue=venue, credential=credential, client=client, spec=spec,
            output_root=str(tmp_path))
        provisioner.destroy(aspects=confirm_aspects)
        assert [i.identifier for i in client.list_instances(aspects=None)] \
            == ["i-foreign"]
    return


def test_legacy_named_instance_recorded_by_the_run_is_matched(
        venue, credential, aspects, confirm_aspects, tmp_path) -> None:
    """
        MYT-083 (D42 P1): an instance applied under the legacy name is still
        this run's when the run's sidecar records its id: apply skips it and
        destroy removes it.
    """
    client = MockLambdalabsClient()
    legacy_name = legacy_instance_name_for(spec_name="trainer",
                                           run_id=_RUN_ID)
    _seed(client=client, identifier="i-legacy", name=legacy_name)
    LlSidecarTag(runid=_RUN_ID, output_root=str(tmp_path)).write(
        neutral_tags={}, instance_id="i-legacy")

    provisioner = LambdalabsCloudProvisioner(
        venue=venue, credential=credential, client=client,
        spec=basic_spec(), output_root=str(tmp_path))
    result = provisioner.apply(aspects=aspects)
    assert "trainer" in result.skipped
    assert client.launch_calls == 0

    inventory = provisioner.inventory(aspects=aspects)
    assert [r.venue_id for r in inventory if r.kind == "instance"] == \
        ["i-legacy"]

    provisioner.destroy(aspects=confirm_aspects)
    assert client.list_instances(aspects=None) == []
    return


def test_new_instances_use_the_run_scoped_name(venue, credential, aspects,
                                               tmp_path) -> None:
    """
        MYT-083: apply launches under the run-scoped name.
    """
    client = MockLambdalabsClient()
    LambdalabsCloudProvisioner(
        venue=venue, credential=credential, client=client,
        spec=basic_spec(), output_root=str(tmp_path)).apply(aspects=aspects)
    names = [i.name for i in client.list_instances(aspects=None)]
    assert names == [instance_name_for(spec_name="trainer", run_id=_RUN_ID)]
    return
