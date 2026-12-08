"""
    .. module:: test_twingate_join
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests for Twingate connector joins (D80): validation, the
        connector key, connector creation at render time, partial-failure
        cleanup, destroy (idempotent, durable by name) and secrecy of the
        connector tokens.  Everything runs against an in-memory fake of the
        Twingate control plane.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import json
import logging

from typing import Any, List, Optional

from ccai import testbase

from ccai.errors.exceptions import ConfigurationError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.cloudinit.vpncloudinitrenderer import (
    render_azure_cse, render_cloud_init
)
from ccai.provisioning.cloudinit.cloudinitrenderererror import (
    CloudInitRendererError
)
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.vpn.twingatejoin import (
    TWINGATE_CONNECTOR_KIND, TWINGATE_REMOTE_NETWORK_KIND,
    TwingateConnectorKey, destroy_twingate_joins, twingate_join_problems,
    twingate_join_resources, twingate_ledger
)
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.venuevalidation import vpn_join_errors
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkey
from ccai.provisioning.venues.vpncleanup import deregister_devices_by_hostname

from ccai.tests.provisioning.venues._twingatecontrolplanefake import (
    FakeTwingateControlPlane, FakeTwingateTenant
)
from ccai.tests.provisioning.venues._vpncontrolplanedouble import (
    RecordingVPNControlPlane
)


RUN_ID = "run7"


def _join(**overrides: Any) -> VPNJoinSpec:
    fields = {"provider": "twingate", "control_plane_credential": "tg-svc",
              "hostname_template": "{instance_name}-{run_id}",
              "connector_only": True, "network": "lab-net"}
    fields.update(overrides)
    rtnval = VPNJoinSpec(**fields)
    return rtnval


def _instance(*, name: str = "web", family: str = "ubuntu",
              join: Optional[VPNJoinSpec] = None) -> CloudInstance:
    image = CloudImage(family=family, version="22.04", architecture="x86_64")
    rtnval = CloudInstance(name=name, profile_ref="default", image=image,
                           size="small", subnet="sub-a",
                           vpn_join=join if join is not None else _join())
    return rtnval


def _aspects(*, runid: str = RUN_ID, confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm)
    return rtnval


class _LogCapture(logging.Handler):

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: List[str] = []
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())
        return


def _capture_logs() -> _LogCapture:
    handler = _LogCapture()
    root = logging.getLogger()
    root.addHandler(handler)
    handler.previous_level = root.level
    root.setLevel(logging.DEBUG)
    return handler


def _release_logs(handler: _LogCapture) -> None:
    root = logging.getLogger()
    root.removeHandler(handler)
    root.setLevel(handler.previous_level)
    return


def _assert_no_tokens(*, tenant: FakeTwingateTenant, texts: List[str]) -> None:
    for token in tenant.issued_tokens:
        for text in texts:
            assert token not in text, "a connector token leaked"
    return


def _connector_conf(doc: dict) -> str:
    entries = [entry for entry in doc["write_files"]
               if entry["path"] == "/etc/twingate/connector.conf"]
    rtnval = entries[0]["content"]
    return rtnval


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def test_a_complete_twingate_join_passes_validation() -> None:
    instance = _instance()
    assert twingate_join_problems(instance=instance) == []
    assert vpn_join_errors(instances=[instance], venue_name="v") == []
    return


def test_validation_names_every_offending_field() -> None:
    join = _join(network=None, hostname_template="{index}-{name}",
                 advertise_tags=["tag:x"], advertise_routes=["10.0.0.0/24"],
                 connector_token_credential="tg-tokens")
    errors = vpn_join_errors(instances=[_instance(join=join)], venue_name="v")
    assert len(errors) == 1
    text = errors[0]["error"]
    assert errors[0]["resource"] == "web"
    for field in ("vpn_join.network", "{run_id}", "{index}",
                  "vpn_join.advertise_tags", "vpn_join.advertise_routes",
                  "vpn_join.connector_token_credential"):
        assert field in text, field
    assert "Twingate" in text
    return


def test_validation_refuses_windows_images() -> None:
    errors = vpn_join_errors(
        instances=[_instance(family="windows-server")], venue_name="v")
    assert len(errors) == 1
    assert "image.family" in errors[0]["error"]
    assert "Linux only" in errors[0]["error"]
    return


# ----------------------------------------------------------------------
# The connector key
# ----------------------------------------------------------------------


def test_mint_returns_a_key_and_creates_nothing() -> None:
    control_plane = FakeTwingateControlPlane()
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    assert isinstance(key, TwingateConnectorKey)
    assert control_plane.tenant.calls == []
    assert key.connector_name == "web-run7"
    assert "SECRET" not in str(key) and "SECRET" not in repr(key)
    return


def test_mint_refuses_an_invalid_join() -> None:
    with testbase.raises(ConfigurationError) as caught:
        mint_vpn_authkey(instance=_instance(join=_join(network=None)),
                         vpn_control_plane=FakeTwingateControlPlane(),
                         aspects=_aspects())
    assert "vpn_join.network" in str(caught.exception)
    return


def test_mint_refuses_a_control_plane_without_twingate_operations() -> None:
    with testbase.raises(ConfigurationError) as caught:
        mint_vpn_authkey(instance=_instance(),
                         vpn_control_plane=RecordingVPNControlPlane(),
                         aspects=_aspects())
    text = str(caught.exception)
    assert "codecraftai-restclient-twingate>=1.4.0" in text
    assert "remote_networks.get_by_name" in text
    return


# ----------------------------------------------------------------------
# Apply (render time)
# ----------------------------------------------------------------------


def test_render_creates_network_connector_and_tokens() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    logs = _capture_logs()
    try:
        key = mint_vpn_authkey(instance=_instance(),
                               vpn_control_plane=control_plane,
                               aspects=_aspects())
        doc = render_cloud_init(spec=_join(), authkey=key,
                                rendered_hostname="web-run7",
                                image_family="ubuntu")
    finally:
        _release_logs(logs)

    assert tenant.operations() == [
        "remote_networks.get_by_name", "remote_networks.create",
        "remote_networks.iter_connectors", "connectors.create",
        "connectors.generate_tokens"]
    created = tenant.calls[3][1]
    assert created["name"] == "web-run7"
    connector = list(tenant.connectors.values())[0]
    access, refresh = tenant.issued_tokens
    assert _connector_conf(doc) == ("TWINGATE_NETWORK=acme\n"
                                    "TWINGATE_ACCESS_TOKEN={}\n"
                                    "TWINGATE_REFRESH_TOKEN={}\n").format(
                                        access, refresh)
    bringup = [entry["content"] for entry in doc["write_files"]
               if entry["path"] == "/etc/twingate/bringup.sh"][0]
    assert "https://binaries.twingate.com/connector/setup.sh" in bringup
    assert "set -x" not in bringup
    _assert_no_tokens(tenant=tenant,
                      texts=[bringup, json.dumps(doc["runcmd"]), repr(key)]
                      + logs.lines)

    resources = twingate_join_resources(vpn_control_plane=control_plane,
                                        run_id=RUN_ID)
    kinds = sorted((r.kind, r.venue_id) for r in resources)
    network_id = list(tenant.networks.keys())[0]
    assert kinds == sorted([(TWINGATE_CONNECTOR_KIND, connector.connector_id),
                            (TWINGATE_REMOTE_NETWORK_KIND, network_id)])
    _assert_no_tokens(tenant=tenant, texts=[repr(r.to_dict()) for r in resources])
    return


def test_existing_remote_network_is_used_not_recorded_as_created() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    network = tenant.add_network(name="lab-net")
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    render_cloud_init(spec=_join(), authkey=key, rendered_hostname="web-run7",
                      image_family="ubuntu")
    assert "remote_networks.create" not in tenant.operations()
    connector = list(tenant.connectors.values())[0]
    assert connector.remote_network_id == network.remote_network_id
    kinds = [r.kind for r in twingate_join_resources(
        vpn_control_plane=control_plane, run_id=RUN_ID)]
    assert kinds == [TWINGATE_CONNECTOR_KIND]
    return


def test_rendering_twice_resolves_the_key_once() -> None:
    control_plane = FakeTwingateControlPlane()
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    first = render_cloud_init(spec=_join(), authkey=key,
                              rendered_hostname="web-run7", image_family="ubuntu")
    second = render_azure_cse(spec=_join(), authkey=key,
                              rendered_hostname="web-run7", image_family="ubuntu")
    assert control_plane.tenant.operations().count("connectors.create") == 1
    assert control_plane.tenant.operations().count("connectors.generate_tokens") == 1
    access = control_plane.tenant.issued_tokens[0]
    assert access in _connector_conf(first)
    assert access in second["protectedSettings"]["commandToExecute"]
    assert "fileUris" in second["settings"]
    assert access not in json.dumps(second["settings"])
    return


def test_windows_render_refuses_before_creating_anything() -> None:
    control_plane = FakeTwingateControlPlane()
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    with testbase.raises(CloudInitRendererError):
        render_azure_cse(spec=_join(), authkey=key, rendered_hostname="w",
                         image_family="windows-server")
    assert control_plane.tenant.calls == []
    return


def test_a_connector_left_by_a_failed_apply_is_reused() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    network = tenant.add_network(name="lab-net")
    leftover = tenant.add_connector(name="web-run7",
                                    remote_network_id=network.remote_network_id)
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    render_cloud_init(spec=_join(), authkey=key, rendered_hostname="web-run7",
                      image_family="ubuntu")
    assert "connectors.create" not in tenant.operations()
    assert tenant.calls[-1] == ("connectors.generate_tokens",
                                {"connector_id": leftover.connector_id})
    return


def test_token_failure_removes_the_connector_and_the_new_network() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    tenant.fail(operation="connectors.generate_tokens",
                error=RuntimeError("Twingate connectorGenerateTokens did not succeed."))
    logs = _capture_logs()
    try:
        key = mint_vpn_authkey(instance=_instance(),
                               vpn_control_plane=control_plane,
                               aspects=_aspects())
        with testbase.raises(RuntimeError) as caught:
            render_cloud_init(spec=_join(), authkey=key,
                              rendered_hostname="web-run7", image_family="ubuntu")
    finally:
        _release_logs(logs)

    assert "did not succeed" in str(caught.exception)
    assert tenant.connectors == {}
    assert tenant.networks == {}
    operations = tenant.operations()
    assert "connectors.delete" in operations
    # The new network is checked for emptiness before it is removed.
    assert operations[-3:] == ["remote_networks.iter_connectors",
                               "remote_networks.has_resources",
                               "remote_networks.delete"]
    assert twingate_join_resources(vpn_control_plane=control_plane,
                                   run_id=RUN_ID) == []
    _assert_no_tokens(tenant=tenant, texts=logs.lines + [str(caught.exception)])
    return


def test_connector_create_failure_removes_the_new_network() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    tenant.fail(operation="connectors.create", error=RuntimeError("quota"))
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    with testbase.raises(RuntimeError):
        render_cloud_init(spec=_join(), authkey=key, rendered_hostname="web-run7",
                          image_family="ubuntu")
    assert tenant.networks == {}
    return


def test_failed_cleanup_is_left_to_destroy() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    tenant.fail(operation="connectors.generate_tokens", error=RuntimeError("boom"))
    tenant.fail(operation="connectors.delete", error=RuntimeError("API down"))
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    with testbase.raises(RuntimeError) as caught:
        render_cloud_init(spec=_join(), authkey=key, rendered_hostname="web-run7",
                          image_family="ubuntu")
    assert "boom" in str(caught.exception)
    assert len(tenant.connectors) == 1
    assert len(tenant.networks) == 1

    sweep = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=control_plane,
                           instances=[_instance()], run_id=RUN_ID,
                           aspects=_aspects(), sweep=sweep)
    sweep.raise_if_failed()
    assert tenant.connectors == {}
    assert tenant.networks == {}
    return


# ----------------------------------------------------------------------
# Destroy
# ----------------------------------------------------------------------


def _applied(control_plane: FakeTwingateControlPlane,
             names: List[str]) -> None:
    for name in names:
        key = mint_vpn_authkey(instance=_instance(name=name),
                               vpn_control_plane=control_plane,
                               aspects=_aspects())
        render_cloud_init(spec=_join(), authkey=key,
                          rendered_hostname="{}-run7".format(name),
                          image_family="ubuntu")
    return


def test_destroy_removes_connectors_and_the_created_network_idempotently() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    _applied(control_plane, ["web", "db"])
    assert len(tenant.connectors) == 2
    assert tenant.operations().count("remote_networks.create") == 1

    instances = [_instance(name="web"), _instance(name="db")]
    sweep = DestroySweep(venue_name="v")
    deleted = destroy_twingate_joins(vpn_control_plane=control_plane,
                                     instances=instances, run_id=RUN_ID,
                                     aspects=_aspects(), sweep=sweep)
    sweep.raise_if_failed()
    assert len(deleted) == 2
    assert tenant.connectors == {}
    assert tenant.networks == {}

    again = DestroySweep(venue_name="v")
    deleted = destroy_twingate_joins(vpn_control_plane=control_plane,
                                     instances=instances, run_id=RUN_ID,
                                     aspects=_aspects(), sweep=again)
    again.raise_if_failed()
    assert deleted == []
    return


def test_destroy_in_a_fresh_process_finds_the_connectors_by_name() -> None:
    tenant = FakeTwingateTenant()
    applying = FakeTwingateControlPlane(tenant=tenant)
    other = tenant.add_network(name="other-net")
    foreign = tenant.add_connector(name="web-run8",
                                   remote_network_id=other.remote_network_id)
    _applied(applying, ["web"])
    ours = [c for c in tenant.connectors.values() if c.name == "web-run7"]
    assert len(ours) == 1

    fresh = FakeTwingateControlPlane(tenant=tenant)
    assert twingate_ledger(vpn_control_plane=fresh, run_id=RUN_ID) is None
    sweep = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=fresh, instances=[_instance()],
                           run_id=RUN_ID, aspects=_aspects(), sweep=sweep)
    sweep.raise_if_failed()
    assert ours[0].connector_id not in tenant.connectors
    assert foreign.connector_id in tenant.connectors
    # Without the apply record the network is never assumed to be the run's.
    assert any(n.name == "lab-net" for n in tenant.networks.values())
    return


def test_destroy_keeps_a_created_network_that_others_still_use() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    _applied(control_plane, ["web"])
    network_id = list(tenant.networks.keys())[0]
    stranger = tenant.add_connector(name="someone-else",
                                    remote_network_id=network_id)
    sweep = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=control_plane,
                           instances=[_instance()], run_id=RUN_ID,
                           aspects=_aspects(), sweep=sweep)
    sweep.raise_if_failed()
    assert network_id in tenant.networks
    assert list(tenant.connectors.keys()) == [stranger.connector_id]

    tenant.connectors.clear()
    tenant.resources[network_id] = ["R1"]
    sweep = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=control_plane,
                           instances=[_instance()], run_id=RUN_ID,
                           aspects=_aspects(), sweep=sweep)
    sweep.raise_if_failed()
    assert network_id in tenant.networks
    return


def test_destroy_attempts_every_connector_and_reports_failures() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    _applied(control_plane, ["web", "db"])
    tenant.fail(operation="connectors.delete", error=RuntimeError("API down"))
    sweep = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=control_plane,
                           instances=[_instance(name="web"), _instance(name="db")],
                           run_id=RUN_ID, aspects=_aspects(), sweep=sweep)
    assert len(sweep.failures) == 1
    assert len(tenant.connectors) == 1
    # The network still holds the connector that failed: it is kept.
    assert len(tenant.networks) == 1
    with testbase.raises(ProvisioningDestroyError):
        sweep.raise_if_failed()

    retry = DestroySweep(venue_name="v")
    destroy_twingate_joins(vpn_control_plane=control_plane,
                           instances=[_instance(name="web"), _instance(name="db")],
                           run_id=RUN_ID, aspects=_aspects(), sweep=retry)
    retry.raise_if_failed()
    assert tenant.connectors == {}
    assert tenant.networks == {}
    return


def test_hostname_cleanup_deletes_twingate_connectors() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    _applied(control_plane, ["web"])
    other = tenant.add_connector(name="web-run8",
                                 remote_network_id=list(tenant.networks)[0])
    deleted = deregister_devices_by_hostname(vpn_control_plane=control_plane,
                                             hostnames=["web-run7"],
                                             aspects=_aspects())
    assert len(deleted) == 1
    assert list(tenant.connectors.keys()) == [other.connector_id]
    return


# ----------------------------------------------------------------------
# A venue end to end (AWS, fake EC2)
# ----------------------------------------------------------------------


def _aws_provisioner(*, control_plane: Any, ec2: Any) -> Any:
    from ccai.tests.provisioning.venues.aws.test_mythos_partA import (
        _factory, _provisioner
    )
    from ccai.tests.provisioning.venues.aws._specfactory import basic_spec

    spec = basic_spec()
    spec.instances[0].vpn_join = _join(hostname_template="aws-{instance_name}-{run_id}")
    rtnval = _provisioner(spec=spec, factory=_factory(ec2=ec2), vpn=control_plane)
    return rtnval


def test_aws_apply_and_destroy_with_a_twingate_join() -> None:
    from ccai.tests.provisioning.venues.aws.test_mythos_partA import (
        _RecordingEc2
    )

    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    ec2 = _RecordingEc2()
    provisioner = _aws_provisioner(control_plane=control_plane, ec2=ec2)
    provisioner.validate(aspects=_aspects())
    provisioner.apply(aspects=_aspects())

    connector = list(tenant.connectors.values())[0]
    assert connector.name == "aws-inst-a-run7"
    raw = ec2.named("run_instances")[0].get("UserData", "")
    user_data = base64.b64decode(raw).decode("utf-8")
    access, refresh = tenant.issued_tokens
    assert "TWINGATE_ACCESS_TOKEN={}".format(access) in user_data
    assert "/etc/twingate/bringup.sh" in user_data

    kinds = sorted(r.kind for r in provisioner.vpn_join_resources(aspects=_aspects()))
    assert kinds == [TWINGATE_CONNECTOR_KIND, TWINGATE_REMOTE_NETWORK_KIND]

    # A re-apply finds the instance and renders nothing: no new connector,
    # no regenerated (and so invalidated) tokens.
    provisioner.apply(aspects=_aspects())
    assert tenant.operations().count("connectors.create") == 1
    assert tenant.operations().count("connectors.generate_tokens") == 1

    provisioner.destroy(aspects=_aspects(confirm=True))
    assert tenant.connectors == {}
    assert tenant.networks == {}
    return


# ----------------------------------------------------------------------
# The engine records the connectors and does not "verify" them
# ----------------------------------------------------------------------


def test_engine_records_connectors_and_destroys_them() -> None:
    from ccai.provisioning.cloudprovisionerregistry import (
        CloudProvisionerRegistry
    )
    from ccai.provisioning.provisioningengine import ProvisioningEngine
    from ccai.tests.provisioning.engine.test_engine_pipeline import (
        MockCloudProvisioner, _venue
    )

    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant

    class _JoiningProvisioner(MockCloudProvisioner):

        def apply(self, *, aspects: Any) -> Any:
            result = super().apply(aspects=aspects)
            for created in result.created:
                if created.kind != "instance":
                    continue
                instance = _instance(name=created.name)
                key = mint_vpn_authkey(instance=instance,
                                       vpn_control_plane=self._vpn_control_plane,
                                       aspects=aspects)
                render_cloud_init(spec=instance.vpn_join, authkey=key,
                                  rendered_hostname=key.connector_name,
                                  image_family="ubuntu")
            return result

    provisioner = _JoiningProvisioner(venue=_venue("mock-east"),
                                      venue_spec={"instances": [{"name": "web"}]})
    provisioner._vpn_control_plane = control_plane
    registry = CloudProvisionerRegistry()
    registry.register(name="mock-east", provisioner=provisioner)
    engine = ProvisioningEngine(
        spec={"apod": {"name": "lab"}, "venues": [{"name": "mock-east"}],
              "instances": [{"name": "web"}]},
        registry=registry, runid=RUN_ID)

    results = engine.apply(aspects=ProvisioningAspects())
    kinds = sorted(r.kind for r in results["mock-east"].created
                   if r.kind.startswith("vpn_"))
    assert kinds == [TWINGATE_CONNECTOR_KIND, TWINGATE_REMOTE_NETWORK_KIND]
    assert len(tenant.connectors) == 1
    _assert_no_tokens(tenant=tenant,
                      texts=[repr(r.to_dict()) for r in results["mock-east"].created])

    engine.destroy(aspects=ProvisioningAspects(confirm=True, runid=RUN_ID))
    assert tenant.connectors == {}
    assert tenant.networks == {}
    return


# ----------------------------------------------------------------------
# Review fixes (D80 follow-up)
# ----------------------------------------------------------------------


def test_template_without_a_per_instance_token_is_refused() -> None:
    """
        'tg-{run_id}' would give every instance the same connector; the
        second token generation would cut off the first host.
    """
    problems = twingate_join_problems(
        instance=_instance(join=_join(hostname_template="tg-{run_id}")))
    assert any("{name}" in p and "hostname_template" in p for p in problems)
    return


def test_instances_rendering_the_same_connector_name_are_refused() -> None:
    join = _join(hostname_template="{name}-{run_id}")
    errors = vpn_join_errors(instances=[_instance(name="web_1", join=join),
                                        _instance(name="web-1", join=join)],
                             venue_name="v")
    assert len(errors) == 1
    assert "web_1, web-1" in errors[0]["resource"]
    assert "same connector name" in errors[0]["error"]
    return


def test_a_second_instance_never_regenerates_a_minted_connector() -> None:
    """
        Even past validation, a connector this run minted for one instance
        is never handed (and re-tokened) to another.
    """
    control_plane = FakeTwingateControlPlane()
    join = _join(hostname_template="{name}-{run_id}")
    first = mint_vpn_authkey(instance=_instance(name="web_1", join=join),
                             vpn_control_plane=control_plane, aspects=_aspects())
    render_cloud_init(spec=join, authkey=first, rendered_hostname="web-1-run7",
                      image_family="ubuntu")
    second = mint_vpn_authkey(instance=_instance(name="web-1", join=join),
                              vpn_control_plane=control_plane, aspects=_aspects())
    with testbase.raises(ConfigurationError) as caught:
        render_cloud_init(spec=join, authkey=second, rendered_hostname="web-1-run7",
                          image_family="ubuntu")
    assert "same Twingate connector name" in str(caught.exception)
    assert len(control_plane.tenant.issued_tokens) == 2
    assert control_plane.tenant.operations().count("connectors.generate_tokens") == 1
    return


def test_unknown_tokens_and_invalid_names_are_refused_at_validation() -> None:
    problems = twingate_join_problems(
        instance=_instance(join=_join(hostname_template="{name}-{run_id}-{zone}")))
    assert any("{zone}" in p for p in problems)
    long_template = "x" * 40 + "-{name}-{run_id}"
    problems = twingate_join_problems(
        instance=_instance(join=_join(hostname_template=long_template)))
    assert any("not a valid DNS name" in p for p in problems)
    return


def _image_problems(family: str, version: str) -> List[str]:
    instance = _instance()
    instance.image = CloudImage(family=family, version=version,
                                architecture="x86_64")
    rtnval = twingate_join_problems(instance=instance)
    return rtnval


def test_images_without_apt_or_dnf_are_refused() -> None:
    for family, version in (("amazon-linux", "2"), ("rhel", "7.9")):
        problems = _image_problems(family, version)
        assert len(problems) == 1 and "only yum" in problems[0], (family, problems)
    for family, version in (("amazon-linux", "2023"), ("rhel", "9.4"),
                            ("rocky", "9.3"), ("fedora", "40"),
                            ("debian", "12"), ("ubuntu", "24.04")):
        assert _image_problems(family, version) == [], (family, version)
    return


def test_two_newly_validated_venues_refuse_an_invalid_twingate_join() -> None:
    from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
    from ccai.provisioning.venues.nutanix.nutanixcloudprovisioner import (
        NutanixCloudProvisioner
    )
    from ccai.provisioning.venues.nutanix.ntxerrors import NtxValidationError
    from ccai.provisioning.venues.xcpng.xcpngcloudprovisioner import (
        XcpngCloudProvisioner
    )
    from ccai.provisioning.venues.xcpng.xenerrors import XenValidationError
    from ccai.tests.provisioning.venues.nutanix._mockclient import (
        MockNutanixClient
    )
    from ccai.tests.provisioning.venues.nutanix._specfactory import (
        basic_spec as ntx_spec, make_config
    )
    from ccai.tests.provisioning.venues.xcpng._mockclient import MockXenClient
    from ccai.tests.provisioning.venues.xcpng._specfactory import (
        basic_spec as xen_spec
    )

    bad = _join(hostname_template="tg-{run_id}")
    spec = ntx_spec(with_vpn=True)
    spec.instances[0].vpn_join = bad
    ntx = NutanixCloudProvisioner(
        venue=CloudVenue(name="nutanix-test", provider="nutanix",
                         endpoint="https://prism.example.com:9440",
                         region="homelab", credential="ntx-test"),
        client=MockNutanixClient(), config=make_config(), spec=spec)
    with testbase.raises(NtxValidationError) as caught:
        ntx.validate(aspects=_aspects())
    assert "{name}" in str(caught.exception)

    spec = xen_spec(with_vpn=True)
    spec.instances[0].vpn_join = bad
    xen = XcpngCloudProvisioner(
        venue=CloudVenue(name="xcpng-test", provider="xcpng",
                         endpoint="https://xoa.example.com", region="homelab",
                         credential="xen-test"),
        client=MockXenClient(), spec=spec, vpn_control_plane=None,
        output_root="/nonexistent-not-used")
    with testbase.raises(XenValidationError) as caught:
        xen.validate(aspects=_aspects())
    assert "{name}" in str(caught.exception)
    return


def test_failed_join_keeps_a_new_network_that_is_no_longer_empty() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant

    def someone_adds_a_connector() -> None:
        network_id = list(tenant.networks.keys())[0]
        tenant.add_connector(name="someone-else", remote_network_id=network_id)
        return

    tenant.hooks["connectors.generate_tokens"] = someone_adds_a_connector
    tenant.fail(operation="connectors.generate_tokens", error=RuntimeError("boom"))
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    with testbase.raises(RuntimeError):
        render_cloud_init(spec=_join(), authkey=key, rendered_hostname="web-run7",
                          image_family="ubuntu")
    assert len(tenant.networks) == 1
    assert [c.name for c in tenant.connectors.values()] == ["someone-else"]
    assert "remote_networks.delete" not in tenant.operations()
    return


def test_connector_key_copies_and_pickles_without_secrets() -> None:
    import copy
    import pickle

    control_plane = FakeTwingateControlPlane()
    key = mint_vpn_authkey(instance=_instance(), vpn_control_plane=control_plane,
                           aspects=_aspects())
    key.resolve_twingate_connector()
    assert copy.copy(key) is key
    assert copy.deepcopy({"k": key})["k"] is key
    raw = pickle.dumps(key)
    for token in control_plane.tenant.issued_tokens:
        assert token.encode("utf-8") not in raw
    restored = pickle.loads(raw)
    assert restored == str(key)
    assert not isinstance(restored, TwingateConnectorKey)
    assert control_plane.tenant.operations().count("connectors.generate_tokens") == 1
    return


def test_destroy_cleans_connectors_when_the_venue_teardown_raises() -> None:
    from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
    from ccai.tests.provisioning.engine.test_engine_pipeline import (
        MockCloudProvisioner
    )

    control_plane = FakeTwingateControlPlane()
    _applied(control_plane, ["web"])

    class _BrokenTeardown(MockCloudProvisioner):
        def _destroy_impl(self, *, aspects: Any) -> None:
            raise RuntimeError("venue API down")

    provisioner = _BrokenTeardown(venue=CloudVenue(name="m", provider="mock",
                                                   region="r", credential="c"),
                                  venue_spec={"instances": []})
    provisioner._vpn_control_plane = control_plane
    with testbase.raises(RuntimeError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))
    assert "venue API down" in str(caught.exception)
    assert control_plane.tenant.connectors == {}
    assert control_plane.tenant.networks == {}
    return


def test_destroy_keeps_going_through_rate_limits_and_reports_what_is_left() -> None:
    control_plane = FakeTwingateControlPlane()
    tenant = control_plane.tenant
    _applied(control_plane, ["web", "db", "cache"])
    tenant.fail(operation="connectors.delete",
                error=RuntimeError("Twingate kept answering HTTP 429 (rate limit)"))
    logs = _capture_logs()
    try:
        sweep = DestroySweep(venue_name="v")
        destroy_twingate_joins(
            vpn_control_plane=control_plane,
            instances=[_instance(name=n) for n in ("web", "db", "cache")],
            run_id=RUN_ID, aspects=_aspects(), sweep=sweep)
    finally:
        _release_logs(logs)
    assert len(sweep.failures) == 1
    assert len(tenant.connectors) == 1
    left = [line for line in logs.lines if "left behind" in line]
    survivor = list(tenant.connectors.values())[0]
    assert len(left) == 1 and survivor.name in left[0]
    assert "lab-net" in left[0]
    return


def _persisting_engine(*, tmp: str, control_plane: Any, instances: List[str],
                       existing: Optional[List[str]] = None) -> Any:
    from pathlib import Path

    from ccai.provisioning.cloudprovisionerregistry import (
        CloudProvisionerRegistry
    )
    from ccai.provisioning.model.cloud.provisionedresource import (
        ProvisionedResource
    )
    from ccai.provisioning.provisioningengine import ProvisioningEngine
    from ccai.provisioning.state.provisioningstatestore import (
        ProvisioningStateStore
    )
    from ccai.tests.provisioning.engine.test_engine_pipeline import (
        MockCloudProvisioner, _venue
    )

    class _JoiningProvisioner(MockCloudProvisioner):

        def apply(self, *, aspects: Any) -> Any:
            result = super().apply(aspects=aspects)
            for created in result.created:
                if created.kind != "instance":
                    continue
                instance = _instance(name=created.name)
                key = mint_vpn_authkey(instance=instance,
                                       vpn_control_plane=self._vpn_control_plane,
                                       aspects=aspects)
                render_cloud_init(spec=instance.vpn_join, authkey=key,
                                  rendered_hostname=key.connector_name,
                                  image_family="ubuntu")
            return result

    class _Spec(dict):
        @property
        def instances(self) -> List[Any]:
            return [_instance(name=entry["name"]) for entry in self["instances"]]

    spec = _Spec(instances=[{"name": n} for n in instances])
    provisioner = _JoiningProvisioner(venue=_venue("mock-east"), venue_spec=spec)
    provisioner._vpn_control_plane = control_plane
    for name in existing or []:
        provisioner._inventory.append(ProvisionedResource(
            kind="instance", name=name, venue_id="mock-east-" + name,
            attributes={}, tags={provisioner.OWNER_TAG_KEY:
                                 provisioner.OWNER_TAG_VALUE}))
    registry = CloudProvisionerRegistry()
    registry.register(name="mock-east", provisioner=provisioner)
    rtnval = ProvisioningEngine(
        spec={"apod": {"name": "lab"}, "venues": [{"name": "mock-east"}],
              "instances": [{"name": n} for n in instances]},
        registry=registry, runid=RUN_ID,
        state_store=ProvisioningStateStore(root=Path(tmp)))
    return rtnval


def test_fresh_process_destroy_uses_the_saved_result() -> None:
    import tempfile

    tenant = FakeTwingateTenant()
    with tempfile.TemporaryDirectory() as tmp:
        applying = _persisting_engine(tmp=tmp, control_plane=FakeTwingateControlPlane(
            tenant=tenant), instances=["web", "db"])
        applying.apply(aspects=ProvisioningAspects())
        assert len(tenant.connectors) == 2 and len(tenant.networks) == 1

        destroying = _persisting_engine(tmp=tmp, control_plane=FakeTwingateControlPlane(
            tenant=tenant), instances=["web", "db"])
        destroying.destroy(aspects=ProvisioningAspects(confirm=True, runid=RUN_ID))
    assert tenant.connectors == {}
    # The saved result says the run created the network: it goes too.
    assert tenant.networks == {}
    return


def test_fresh_process_reapply_keeps_ownership_and_removes_dropped_connectors() -> None:
    import tempfile

    tenant = FakeTwingateTenant()
    with tempfile.TemporaryDirectory() as tmp:
        first = _persisting_engine(tmp=tmp, control_plane=FakeTwingateControlPlane(
            tenant=tenant), instances=["web", "db"])
        first.apply(aspects=ProvisioningAspects())
        db_ids = [c.connector_id for c in tenant.connectors.values() if c.name == "db-run7"]

        again = _persisting_engine(tmp=tmp, control_plane=FakeTwingateControlPlane(
            tenant=tenant), instances=["web"], existing=["web"])
        results = again.apply(aspects=ProvisioningAspects())
        assert db_ids[0] not in tenant.connectors
        assert [c.name for c in tenant.connectors.values()] == ["web-run7"]
        assert tenant.operations().count("connectors.generate_tokens") == 2
        kinds = sorted(r.kind for r in results["mock-east"].created
                       if r.kind.startswith("vpn_"))
        assert kinds == [TWINGATE_CONNECTOR_KIND, TWINGATE_REMOTE_NETWORK_KIND]

        last = _persisting_engine(tmp=tmp, control_plane=FakeTwingateControlPlane(
            tenant=tenant), instances=["web"])
        last.destroy(aspects=ProvisioningAspects(confirm=True, runid=RUN_ID))
    assert tenant.connectors == {} and tenant.networks == {}
    return
