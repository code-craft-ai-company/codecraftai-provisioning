"""
    .. module:: test_lifecycle
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: plan/apply/destroy/inventory tests for the DigitalOcean venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase

from ccai.tests.provisioning.venues.digitalocean.factories import (create_digitalocean_do_client, create_digitalocean_raw_client)


from ccai.interfaces.schemasemanticerror import SchemaSemanticError

from ccai.testbase.properties import given
from ccai.testbase.properties import strategies as st

from ccai.restclient.digitalocean.digitaloceanapierror import (
    DigitalOceanApiRequestError
)

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.venues.digitalocean.digitaloceancloudprovisioner import (
    DigitalOceanCloudProvisioner
)
from ccai.provisioning.venues.digitalocean.doclient import (
    DigitalOceanClient
)

from ccai.tests.provisioning.venues.digitalocean._mockclient import MockDigitalOceanRawClient
from ccai.tests.provisioning.venues.digitalocean._specfactory import basic_spec


def _provisioner(*, venue, credential, region_config, do_client, spec,
                 vpn_control_plane=None, output_root=None):
    """
        Helper: build a provisioner.
    """
    rtnval = DigitalOceanCloudProvisioner(
        venue=venue, credential=credential, region_config=region_config,
        spec=spec, client=do_client, vpn_control_plane=vpn_control_plane,
        output_root=output_root,
    )
    return rtnval


class _RecordingVPN:
    """
        Minimal mock IVPNControlPlane recording delete_device calls.
    """

    def __init__(self) -> None:
        """
            Construct.
        """
        self.deleted_ids: list = []
        self.minted_authkey: str = "tskey-test"
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool, tags: list,
                     ttl_seconds: int, aspects=None) -> str:
        """
            Mint the deterministic key (IVPNControlPlane protocol; MYT-081,
            D42 P5).
        """
        rtnval = self.minted_authkey
        return rtnval

    def list_devices(self, *, aspects=None) -> list:
        """
            No registered devices.
        """
        rtnval: list = []
        return rtnval


    def delete_device(self, *, device_id: str, aspects) -> None:
        """
            Record the deletion.
        """
        self.deleted_ids.append(device_id)
        return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_plan_then_apply_creates_resources(venue, credential, region_config,
                                           raw_client, do_client, aspects) -> None:
    """
        First plan reports CREATEs; apply produces matching resources.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    plan = provisioner.plan(aspects=aspects)
    intents = [a.intent for a in plan.actions]
    assert PlannedActionIntent.CREATE.value in intents

    result = provisioner.apply(aspects=aspects)
    kinds = {r.kind for r in result.created}
    assert {"network", "sg", "keypair", "instance", "volume",
            "bucket"}.issubset(kinds)
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_replan_after_apply_is_all_skip(venue, credential, region_config,
                                        raw_client, do_client, aspects) -> None:
    """
        After apply, a re-plan emits no CREATE actions.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    provisioner.apply(aspects=aspects)

    plan = provisioner.plan(aspects=aspects)
    creates = [a for a in plan.actions
               if a.intent == PlannedActionIntent.CREATE.value]
    assert len(creates) == 0
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_apply_with_vpn_join_injects_user_data(venue, credential,
                                               region_config, raw_client,
                                               do_client, aspects) -> None:
    """
        A Droplet with vpn_join carries cloud-init user_data referencing the
        tailscale bring-up.
    """
    spec = basic_spec(with_vpn=True)
    vpn = _RecordingVPN()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec, vpn_control_plane=vpn,
    )
    provisioner.apply(aspects=aspects)

    found = False
    for droplet in raw_client.store["droplets"].values():
        user_data = droplet.get("user_data", "")
        if "tailscale" in user_data and "bringup" in user_data:
            found = True
    assert found is True
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_destroy_requires_confirm(venue, credential, region_config,
                                  raw_client, do_client, aspects) -> None:
    """
        destroy without aspects.confirm=True raises.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    provisioner.apply(aspects=aspects)
    with testbase.raises(SchemaSemanticError):
        provisioner.destroy(aspects=aspects)
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_destroy_reverses_apply(venue, credential, region_config, raw_client, do_client,
                                aspects, confirm_aspects) -> None:
    """
        After destroy, the inventory comes back empty.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    provisioner.apply(aspects=aspects)
    inventory_before = provisioner.inventory(aspects=aspects)
    assert len(inventory_before) > 0

    provisioner.destroy(aspects=confirm_aspects)

    inventory_after = provisioner.inventory(aspects=aspects)
    assert len(inventory_after) == 0
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_destroy_calls_vpn_delete_device(venue, credential, region_config,
                                         raw_client, do_client, aspects,
                                         confirm_aspects) -> None:
    """
        destroy de-registers the Tailscale device via the control plane.
    """
    spec = basic_spec(with_vpn=True)
    vpn = _RecordingVPN()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec, vpn_control_plane=vpn,
    )
    provisioner.apply(aspects=aspects)
    provisioner.record_vpn_device(instance_name="droplet-a",
                                  device_id="device-do-1")

    provisioner.destroy(aspects=confirm_aspects)
    assert "device-do-1" in vpn.deleted_ids
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_inventory_is_persisted(venue, credential, region_config, raw_client, do_client,
                                aspects, tmp_path) -> None:
    """
        inventory writes a do-inventory.json under the output root.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec, output_root=str(tmp_path),
    )
    provisioner.apply(aspects=aspects)
    provisioner.inventory(aspects=aspects)

    out_file = tmp_path / "provisioning" / "dotestrun01" / "do-inventory.json"
    assert out_file.exists()
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_spaces_bucket_created_and_skipped(venue, credential, region_config,
                                           raw_client, do_client,
                                           aspects) -> None:
    """
        A Spaces bucket is created on first apply and SKIPped on re-apply.
    """
    spec = basic_spec()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    first = provisioner.apply(aspects=aspects)
    assert any(r.kind == "bucket" for r in first.created)
    assert len(raw_client.store["spaces"]) == 1

    second = provisioner.apply(aspects=aspects)
    assert "bkt-a" in second.skipped
    return


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_dns_record_created_and_skipped(venue, credential, region_config,
                                        raw_client, do_client, aspects) -> None:
    """
        A DNS record is created on first apply and SKIPped on re-apply.
    """
    spec = basic_spec(with_dns=True)
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )
    first = provisioner.apply(aspects=aspects)
    assert any(r.kind == "dns" for r in first.created)

    second = provisioner.apply(aspects=aspects)
    assert "api" in second.skipped
    return


class _RefusingVolumeActions:
    """
        A ``volume_actions`` double whose attach the API refuses.
    """

    def post_by_id(self, *, volume_id: str, body: dict) -> dict:
        """Refuse the volume action."""
        raise DigitalOceanApiRequestError(
            "The DigitalOcean request failed.", status=422,
            reason="Droplet already has a pending event.")


@testbase.attach.parameter(create_digitalocean_do_client, identifier="do_client")
@testbase.attach.parameter(create_digitalocean_raw_client, identifier="raw_client")
def test_apply_volume_attach_failure_propagates(venue, credential,
                                                region_config, raw_client,
                                                do_client, aspects) -> None:
    """
        A failure attaching a newly created volume reaches the caller rather
        than reporting a volume its droplet never received.
    """
    spec = basic_spec()
    raw_client.volume_actions = _RefusingVolumeActions()
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=do_client, spec=spec,
    )

    with testbase.raises(DigitalOceanApiRequestError) as caught:
        provisioner.apply(aspects=aspects)

    assert caught.exception.status == 422
    return


@given(with_vpn=st.booleans(), with_dns=st.booleans(), constraints={"max_examples": 25})
def test_apply_idempotent(venue, credential, region_config, with_vpn,
                          with_dns) -> None:
    """
        apply ∘ apply is idempotent: a second apply creates nothing.
    """
    raw = MockDigitalOceanRawClient()
    client = DigitalOceanClient(credential=credential, raw_client=raw,
                                spaces_client=raw.spaces)
    aspects = ProvisioningAspects(runid="idem01", verify_timeout=5.0,
                                  verify_interval=0.01)
    spec = basic_spec(with_vpn=with_vpn, with_dns=with_dns)
    # MYT-081 (D42 P5): a vpn_join needs a control plane to mint its key.
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=client, spec=spec, vpn_control_plane=_RecordingVPN(),
    )
    provisioner.apply(aspects=aspects)
    second = provisioner.apply(aspects=aspects)

    assert len(second.created) == 0
    assert len(second.skipped) > 0
    return


@given(with_vpn=st.booleans(), with_dns=st.booleans(), constraints={"max_examples": 25})
def test_destroy_is_inverse_of_apply(venue, credential, region_config,
                                     with_vpn, with_dns) -> None:
    """
        destroy ∘ apply leaves no owned resources behind.
    """
    raw = MockDigitalOceanRawClient()
    client = DigitalOceanClient(credential=credential, raw_client=raw,
                                spaces_client=raw.spaces)
    aspects = ProvisioningAspects(runid="inv01", verify_timeout=5.0,
                                  verify_interval=0.01)
    confirm = ProvisioningAspects(runid="inv01", confirm=True,
                                  verify_timeout=5.0, verify_interval=0.01)
    spec = basic_spec(with_vpn=with_vpn, with_dns=with_dns)
    # MYT-081 (D42 P5): a vpn_join needs a control plane to mint its key.
    provisioner = _provisioner(
        venue=venue, credential=credential, region_config=region_config,
        do_client=client, spec=spec, vpn_control_plane=_RecordingVPN(),
    )
    provisioner.apply(aspects=aspects)
    provisioner.destroy(aspects=confirm)

    assert len(provisioner.inventory(aspects=aspects)) == 0
    assert len(raw.store["droplets"]) == 0
    assert len(raw.store["vpcs"]) == 0
    assert len(raw.store["volumes"]) == 0
    assert len(raw.store["firewalls"]) == 0
    return
