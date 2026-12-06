"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               libvirt venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import tempfile

from typing import Any, List

from ccai import testbase

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudnetwork import CloudNetwork
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.libvirt.libvirtcloudprovisioner import (
    LibvirtCloudProvisioner
)
from ccai.provisioning.venues.libvirt.libvirtspec import LibvirtSpec
from ccai.provisioning.venues.libvirt.lvapplystages import LvApplyResult
from ccai.provisioning.venues.libvirt.lverrors import LvValidationError
from ccai.provisioning.venues.libvirt.lvnaming import resource_name_for

from ccai.tests.provisioning.venues.libvirt._mockclient import (
    MockLibvirtClient
)
from ccai.tests.provisioning.venues.libvirt._specfactory import (
    BASE_IMAGE_VOLUME, basic_spec, make_config, make_instance,
    make_keypair, make_network
)


def _venue() -> CloudVenue:
    rtnval = CloudVenue(name="libvirt-test", provider="libvirt",
                        endpoint="qemu:///system", region="local",
                        credential="lv-test")
    return rtnval


def _aspects(runid: str = "testrun01", confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm,
                                 verify_timeout=30.0, verify_interval=0.05)
    return rtnval


def _seeded_client() -> MockLibvirtClient:
    client = MockLibvirtClient()
    client.seed_base_image(pool="images", volume_name=BASE_IMAGE_VOLUME)
    return client


def _provisioner(*, spec: LibvirtSpec, client: Any, output_root: str,
                 vpn_control_plane: Any = None) -> LibvirtCloudProvisioner:
    rtnval = LibvirtCloudProvisioner(venue=_venue(), client=client,
                                     config=make_config(), spec=spec,
                                     vpn_control_plane=vpn_control_plane,
                                     output_root=output_root)
    return rtnval


class _ProtocolVpnControlPlane:
    """
        Implements only the IVPNControlPlane contract (mint_authkey,
        delete_device): no 'minted_authkey' attribute, like the real
        tailscale client.
    """

    def __init__(self) -> None:
        self.minted: List[str] = []
        self.deleted: List[str] = []
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        key = "tskey-auth-{:04d}".format(len(self.minted) + 1)
        self.minted.append(key)
        return key

    def list_devices(self, *, aspects: Any) -> list:
        return []

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        self.deleted.append(device_id)
        return


class _NoUploadVolumes:
    """
        Volumes group without upload_volume, like interop-libvirt 1.3.0.
    """

    def __init__(self, *, inner: Any) -> None:
        self._inner = inner
        return

    def __getattr__(self, name: str) -> Any:
        if name == "upload_volume":
            raise AttributeError(name)
        return getattr(self._inner, name)


def _no_upload_client() -> MockLibvirtClient:
    client = _seeded_client()
    client.volumes = _NoUploadVolumes(inner=client.volumes)
    return client


def test_myt084_seed_without_upload_route_fails_validate():
    """
        MYT-084 (D42): with no volume-upload route in the client, a spec
        whose instance needs a cloud-init seed fails validate and apply
        creates nothing, instead of attaching an empty seed volume.
    """
    with tempfile.TemporaryDirectory() as tmp:
        client = _no_upload_client()
        prov = _provisioner(spec=basic_spec(), client=client,
                            output_root=tmp)
        with testbase.raises(LvValidationError):
            prov.validate(aspects=_aspects())
        with testbase.raises(LvValidationError):
            prov.apply(aspects=_aspects())
        assert client.networks.list_networks(aspects=None) == []
    return


def test_myt084_seed_iso_is_built_and_uploaded():
    """
        MYT-084: the seed is a real NoCloud ISO (label cidata) carrying the
        rendered user-data, uploaded into the seed volume.
    """
    with tempfile.TemporaryDirectory() as tmp:
        client = _seeded_client()
        prov = _provisioner(spec=basic_spec(), client=client,
                            output_root=tmp)
        prov.apply(aspects=_aspects())
    assert len(client.uploaded) == 1
    (pool, name), image = list(client.uploaded.items())[0]
    assert name.endswith("-seed.iso")
    assert image[16 * 2048 + 1:16 * 2048 + 6] == b"CD001"
    assert b"cidata" in image[16 * 2048:17 * 2048]
    assert b"#cloud-config" in image
    return


def test_myt085_inventory_covers_every_created_resource():
    """
        MYT-085: ProvisioningEngine VERIFY requires every created non-instance
        resource name to appear in inventory(); libvirt inventory lists only
        domains, under venue-side names.
    """
    with tempfile.TemporaryDirectory() as tmp:
        prov = _provisioner(spec=basic_spec(), client=_seeded_client(),
                            output_root=tmp)
        aspects = _aspects()
        result = prov.apply(aspects=aspects)
        names = {r.name for r in prov.inventory(aspects=aspects)}
        missing = [r.name for r in result.created if r.name not in names]
        assert missing == [], "created but not in inventory: {}".format(missing)
    return


def test_myt086_distinct_run_ids_get_distinct_names():
    """
        MYT-086: run ids sharing their first 8 characters map to the same
        venue-side names, so runs adopt/destroy each other's resources.
    """
    a = resource_name_for(spec_name="node", run_id="nightly-2026-12-01")
    b = resource_name_for(spec_name="node", run_id="nightly-2026-12-02")
    assert a != b, "both runs map to {}".format(a)
    return


def test_myt086_destroy_spares_other_run_with_same_prefix():
    """
        MYT-086: destroying run B removes run A's domain when the run ids
        share an 8-character prefix.
    """
    with tempfile.TemporaryDirectory() as tmp:
        client = _seeded_client()
        prov_a = _provisioner(spec=basic_spec(), client=client,
                              output_root=tmp)
        prov_a.apply(aspects=_aspects(runid="nightly-2026-12-01"))
        prov_b = _provisioner(spec=basic_spec(), client=client,
                              output_root=tmp)
        prov_b.destroy(aspects=_aspects(runid="nightly-2026-12-02",
                                        confirm=True))
        live = client.domains.list_domains(aspects=None)
        assert len(live) == 1, "run A's domain was destroyed by run B"
    return


def test_myt421_missing_base_image_is_an_error():
    """
        MYT-421: when the catalog's base-image volume is not in the pool the
        boot disk must not be created blank.
    """
    with tempfile.TemporaryDirectory() as tmp:
        client = MockLibvirtClient()        # base image NOT seeded
        prov = _provisioner(spec=basic_spec(), client=client,
                            output_root=tmp)
        raised = False
        try:
            prov.apply(aspects=_aspects())
        except Exception:
            raised = True
        if raised is False:
            boot = [v for v in client.volumes_state.get("vmstore", {}).values()
                    if v.name.endswith("-boot.qcow2")]
            assert len(boot) == 0, \
                "boot volume created with no backing image: {}".format(
                    [(v.name, getattr(v, "backing_path", None)) for v in boot])
    return


def test_myt594_network_gets_ip_and_dhcp_from_cidr():
    """
        MYT-594: network.cidr must become the libvirt <ip>/<dhcp> config.
    """
    captured: List[Any] = []
    with tempfile.TemporaryDirectory() as tmp:
        client = _seeded_client()
        original = client.networks.define_network

        def _capture(*, spec: Any, aspects: Any) -> Any:
            captured.append(spec)
            return original(spec=spec, aspects=aspects)

        client.networks.define_network = _capture
        prov = _provisioner(spec=basic_spec(), client=client,
                            output_root=tmp)
        prov.apply(aspects=_aspects())
    assert len(captured) == 1
    assert captured[0].ip_address is not None, "no <ip>: no DHCP/NAT addressing"
    assert captured[0].netmask is not None
    return


def test_myt594_instance_attached_to_its_subnet_network():
    """
        MYT-594: an instance whose subnet names the second network is still
        attached to the first network.
    """
    with tempfile.TemporaryDirectory() as tmp:
        spec = LibvirtSpec(
            networks=[CloudNetwork(name="mgmt", cidr="10.10.0.0/24",
                                   region="local"),
                      make_network(name="vmnet")],
            keypairs=[make_keypair()],
            instances=[make_instance()])     # subnet="vmnet"
        prov = _provisioner(spec=spec, client=_seeded_client(),
                            output_root=tmp)
        chosen = prov._apply_stages._network_name_for(
            spec=spec, instance=spec.instances[0], run_id="testrun01")
    assert chosen == resource_name_for(spec_name="vmnet", run_id="testrun01")
    return


def test_myt081_vpn_authkey_is_minted_through_protocol():
    """
        MYT-081 (libvirt site): with a control plane implementing only the
        IVPNControlPlane protocol, no key is minted and user-data carries an
        empty auth key.
    """
    with tempfile.TemporaryDirectory() as tmp:
        vpn = _ProtocolVpnControlPlane()
        prov = _provisioner(spec=basic_spec(with_vpn=True),
                            client=_seeded_client(), output_root=tmp,
                            vpn_control_plane=vpn)
        prov.apply(aspects=_aspects())
    assert len(vpn.minted) == 1, "mint_authkey was never called"
    return


def test_myt595_vpn_device_id_is_not_the_domain_name():
    """
        MYT-595 (libvirt site): apply records the domain name as the VPN
        device id, which destroy then passes to delete_device(device_id=...).
    """
    with tempfile.TemporaryDirectory() as tmp:
        vpn = _ProtocolVpnControlPlane()
        vpn.minted_authkey = "tskey-x"   # let apply proceed on current code
        prov = _provisioner(spec=basic_spec(with_vpn=True),
                            client=_seeded_client(), output_root=tmp,
                            vpn_control_plane=vpn)
        prov.apply(aspects=_aspects())
        prov.destroy(aspects=_aspects(confirm=True))
    venue_name = resource_name_for(spec_name="node", run_id="testrun01")
    assert venue_name not in vpn.deleted, \
        "delete_device called with the domain name {!r}".format(venue_name)
    return


def test_myt086_legacy_named_run_is_still_found():
    """
        D42 P1: a run whose resources carry the pre-1.4 '<name>-<run[:8]>'
        names (verified by the domain's run-id metadata) is planned as
        SKIP and fully destroyed, not duplicated or orphaned.
    """
    with tempfile.TemporaryDirectory() as tmp:
        client = _seeded_client()
        spec = basic_spec()
        old = _provisioner(spec=spec, client=client, output_root=tmp)
        stages = old._apply_stages
        stages.set_legacy_names(legacy=True)
        result = LvApplyResult()
        stages.apply_networks_and_pools(spec=spec, run_id="testrun01",
                                        result=result, aspects=None)
        stages.apply_domains(spec=spec, run_id="testrun01", result=result,
                             vpn_control_plane=None, aspects=None)
        legacy_domain = resource_name_for(spec_name="node",
                                          run_id="testrun01", legacy=True)
        assert [d.name for d in client.domains.list_domains(aspects=None)] \
            == [legacy_domain]

        prov = _provisioner(spec=spec, client=client, output_root=tmp)
        plan = prov.plan(aspects=_aspects())
        assert sorted(a.intent for a in plan.actions) == ["skip", "skip"]
        prov.destroy(aspects=_aspects(confirm=True))
        assert client.domains.list_domains(aspects=None) == []
        assert client.networks.list_networks(aspects=None) == []
    return
