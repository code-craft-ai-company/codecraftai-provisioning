"""
    .. module:: test_restclient_contract
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Contract tests for the VSphere venue against the REAL
        codecraftai-restclient-vsphere groups.  The HTTP session is replaced
        by a recording fake (no network), so the groups build their real
        requests and return their real completed handles.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import contextlib
import json

from typing import Any, Dict, Generator, List, Optional

from ccai import testbase

from ccai.credentials.basiccredential import BasicCredential
from ccai.credentials.vspherecredential import VSphereCredential

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.vsphere.vserrors import (
    VsDestroyIncompleteError, VsValidationError
)
from ccai.provisioning.venues.vsphere.vsphereops import VSphereOps
from ccai.provisioning.venues.vsphere.vspherecloudprovisioner import (
    VSphereCloudProvisioner
)
from ccai.provisioning.venues.vsphere.vspherevenueconfig import (
    VSphereVenueConfig
)

import ccai.restclient.vsphere.apigroups.contentgroup as _contentgroup
import ccai.restclient.vsphere.apigroups.guestgroup as _guestgroup
import ccai.restclient.vsphere.apigroups.vmgroup as _vmgroup
from ccai.restclient.vsphere.vsphereclient import VSphereClient

from ccai.tests.provisioning.venues.vsphere._mockvsphere import (
    MockVSphereOps
)
from ccai.tests.provisioning.venues.vsphere._specfactory import basic_spec


_PATCHED_MODULES = (_vmgroup, _contentgroup, _guestgroup)


class _FakeResponse:
    """
        A successful vCenter answer: 204 without a body, or 200 with a JSON
        body.
    """

    def __init__(self, *, body: Any = None) -> None:
        self._body = body
        if body is None:
            self.status_code = 204
            self.content = b""
        else:
            self.status_code = 200
            self.content = json.dumps(body).encode("utf-8")
        self.text = self.content.decode("utf-8")
        self.headers = {}
        return

    def json(self) -> Any:
        rtnval = self._body
        return rtnval


class _FakeSession:
    """
        Stands in for ReauthenticatingSession: records, never connects.
        ``bodies`` maps an HTTP method to the JSON body to answer with.
    """

    calls: List[Any] = []
    bodies: Dict[str, Any] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        return

    def _record(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        _FakeSession.calls.append((method, url, kwargs))
        rtnval = _FakeResponse(body=_FakeSession.bodies.get(method, None))
        return rtnval

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        rtnval = self._record("POST", url, **kwargs)
        return rtnval

    def put(self, url: str, **kwargs: Any) -> _FakeResponse:
        rtnval = self._record("PUT", url, **kwargs)
        return rtnval

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        rtnval = self._record("GET", url, **kwargs)
        return rtnval

    def delete(self, url: str, **kwargs: Any) -> _FakeResponse:
        rtnval = self._record("DELETE", url, **kwargs)
        return rtnval


@contextlib.contextmanager
def _fake_vcenter(*, bodies: Optional[Dict[str, Any]] = None
                  ) -> Generator[List[Any], None, None]:
    """
        Swap the restclient groups' session for :class:`_FakeSession` and put
        the real one back afterwards.

        :param bodies: Optional ``method -> JSON body`` answers.

        :returns: The recorded ``(method, url, kwargs)`` call list.
    """
    originals = [module.ReauthenticatingSession
                 for module in _PATCHED_MODULES]
    _FakeSession.calls = []
    _FakeSession.bodies = dict(bodies) if bodies is not None else {}
    for module in _PATCHED_MODULES:
        module.ReauthenticatingSession = _FakeSession
    try:
        yield _FakeSession.calls
    finally:
        for module, original in zip(_PATCHED_MODULES, originals):
            module.ReauthenticatingSession = original
    return


def _real_ops() -> VSphereOps:
    """
        Build a VSphereOps around a real VSphereClient (the session is faked
        by :func:`_fake_vcenter`).
    """
    client = VSphereClient(
        host="vcenter.lab",
        credential=BasicCredential(identifier="vs", categories=["basic"],
                                   username="u", password="p"))
    rtnval = VSphereOps(client=client)
    return rtnval


class _ContractOps(MockVSphereOps):
    """
        Mock reads; the write calls go through the real client groups.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._real = _real_ops()
        return

    def create_vm(self, *, spec: Any, aspects: Any) -> Dict[str, Any]:
        rtnval = self._real.create_vm(spec=spec, aspects=aspects)
        return rtnval

    def deploy_library_item(self, *, item_id: str, target: Any,
                            deploy_spec: Any, aspects: Any) -> Dict[str, Any]:
        rtnval = self._real.deploy_library_item(
            item_id=item_id, target=target, deploy_spec=deploy_spec,
            aspects=aspects)
        return rtnval

    def apply_guest_customization(self, *, vm_id: str, spec: Any,
                                  guest_os_family: str,
                                  aspects: Any) -> Dict[str, Any]:
        rtnval = self._real.apply_guest_customization(
            vm_id=vm_id, spec=spec, guest_os_family=guest_os_family,
            aspects=aspects)
        return rtnval

    def power(self, *, vm_id: str, action: str, aspects: Any
              ) -> Dict[str, Any]:
        rtnval = self._real.power(vm_id=vm_id, action=action,
                                  aspects=aspects)
        return rtnval

    def create_port_group(self, *, name: str, vlan_id: int, switch: str,
                          aspects: Any) -> Dict[str, Any]:
        rtnval = self._real.create_port_group(name=name, vlan_id=vlan_id,
                                              switch=switch, aspects=aspects)
        return rtnval


def _config(**overrides: Any) -> VSphereVenueConfig:
    """
        Build the test VSphereVenueConfig.
    """
    fields: Dict[str, Any] = dict(
        host="vcenter.lab", datacenter="DC1", cluster="Cluster1",
        folder="/DC1/vm/ccai", content_library_ids=["lib-1"],
        template_folder="/DC1/vm/templates", nsx_available=False,
        default_tags={"ccai:component": "test"})
    fields.update(overrides)
    rtnval = VSphereVenueConfig(**fields)
    return rtnval


class _MintingVPN:
    """
        A VPN control plane stand-in carrying a minted auth key.
    """
    minted_authkey = "tskey-test-vsphere"

    def mint_authkey(self, *, reusable, ephemeral, tags, ttl_seconds,
                     aspects=None):
        """
            Hand out the fixed test auth key (IVPNControlPlane.mint_authkey).

            :returns: The auth key.
        """
        rtnval = self.minted_authkey
        return rtnval


def _provisioner(*, ops: Any, spec: Any = None,
                 config: Optional[VSphereVenueConfig] = None,
                 vpn_control_plane: Any = None) -> VSphereCloudProvisioner:
    """
        Build a provisioner over ``ops``.
    """
    venue = CloudVenue(name="vsphere-test", provider="vsphere",
                       endpoint="https://vcenter.lab", region="homelab",
                       credential="vsphere-test")
    credential = VSphereCredential(
        identifier="vsphere-test", categories=["vm-venue", "vsphere-basic"],
        username="administrator@vsphere.local", password="secret-value")
    if config is None:
        config = _config()
    rtnval = VSphereCloudProvisioner(venue=venue, credential=credential,
                                     config=config, spec=spec, ops=ops,
                                     vpn_control_plane=vpn_control_plane)
    return rtnval


def _aspects(**overrides: Any) -> ProvisioningAspects:
    """
        Build fast ProvisioningAspects for run ``vsrun01``.
    """
    rtnval = ProvisioningAspects(runid="vsrun01", verify_timeout=1.0,
                                 verify_interval=0.01, **overrides)
    return rtnval


def test_ops_power_sends_a_power_action_spec() -> None:
    """
        MYT-090: VSphereOps.power calls Vm.power with the VmPowerActionSpec
        restclient-vsphere 1.3 requires.
    """
    with _fake_vcenter() as calls:
        _real_ops().power(vm_id="vm-1", action="start", aspects=None)
    assert any(call[0] == "POST" and "vm-1" in call[1]
               and call[2].get("params") == {"action": "start"}
               for call in calls)
    return


def test_ops_create_returns_the_new_vm_id() -> None:
    """
        MYT-090: the created VM id comes back from the TaskResult payload
        instead of being lost.
    """
    with _fake_vcenter(bodies={"POST": "vm-42"}):
        payload = _real_ops().create_vm(
            spec={"name": "n", "guest_os": "UBUNTU_64",
                  "placement": {"folder": "group-v1"}},
            aspects=None)
    assert payload.get("resource_id") == "vm-42"
    return


def test_content_library_apply_reaches_vcenter() -> None:
    """
        MYT-090: the content-library path builds the typed placement and
        deploy specs.
    """
    ops = _ContractOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    with _fake_vcenter() as calls:
        _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
            aspects=_aspects())
    deploys = [call for call in calls if "action=deploy" in call[1]]
    assert len(deploys) == 1
    body = deploys[0][2]["json"]
    assert body["deployment_spec"]["target_vm_name"] == "vsrun01-inst-a"
    return


def test_template_apply_clones_the_template() -> None:
    """
        MYT-090: the template path clones the template VM.
    """
    ops = _ContractOps(library_items={}, template_names=["ubuntu-22.04"])
    with _fake_vcenter() as calls:
        _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
            aspects=_aspects())
    clones = [call for call in calls
              if call[0] == "POST"
              and call[2].get("params") == {"action": "clone"}]
    assert len(clones) == 1
    assert clones[0][2]["json"]["name"] == "vsrun01-inst-a"
    return


def test_guest_bootstrap_reaches_vcenter_as_cloud_init_commands() -> None:
    """
        NEW-C5: the keypair and the bootstrap commands reach the vCenter
        customization PUT (ssh_authorized_keys + run_command_scripts).
    """
    ops = _ContractOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    with _fake_vcenter() as calls:
        _provisioner(ops=ops,
                     spec=basic_spec(with_volume=False, with_vpn=True),
                     vpn_control_plane=_MintingVPN()).apply(
            aspects=_aspects())
    puts = [call for call in calls
            if call[0] == "PUT" and "guest/customization" in call[1]]
    assert len(puts) == 1
    cloud_config = puts[0][2]["json"]["spec"]["configuration_spec"][
        "cloud_config"]["cloudinit"]["userdata"]
    assert "ssh_authorized_keys:" in cloud_config
    assert "runcmd:" in cloud_config
    assert "bringup" in cloud_config
    return


def test_apply_with_a_subnet_does_not_hit_the_removed_port_group_api() -> None:
    """
        NEW-C4: a subnet attaches to its pre-provisioned port group; the
        removed port-group API is never called.
    """
    ops = _ContractOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    result = None
    with _fake_vcenter():
        result = _provisioner(ops=ops,
                              spec=basic_spec(with_volume=False)).apply(
            aspects=_aspects())
    assert "pg-a" in result.skipped
    assert not any(call.startswith("create_port_group")
                   for call in ops.calls)
    return


def test_apply_maps_a_subnet_to_its_configured_port_group() -> None:
    """
        NEW-C4: VSphereVenueConfig.subnet_port_groups names the port group a
        subnet attaches to.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"},
                         port_group_names=["lab-vlan-1020"])
    config = _config(subnet_port_groups={"pg-a": "lab-vlan-1020"})
    result = _provisioner(ops=ops, spec=basic_spec(with_volume=False),
                          config=config).apply(aspects=_aspects())
    inst = [r for r in result.created if r.kind == "instance"][0]
    assert inst.attributes["port_group"] == "lab-vlan-1020"
    return


def test_apply_with_a_missing_port_group_creates_nothing() -> None:
    """
        NEW-C4: a subnet whose port group does not exist is refused before
        any VM is created.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"},
                         port_group_names=[])
    with testbase.raises(VsValidationError) as caught:
        _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
            aspects=_aspects())
    assert "pg-a" in str(caught.exception)
    assert len(ops.vms) == 0
    return


def test_destroy_without_spec_refuses() -> None:
    """
        MYT-427: destroy with spec=None no longer reports success while the
        run's VMs keep running.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
        aspects=_aspects())
    assert len(ops.vms) == 1

    bare = _provisioner(ops=ops, spec=None)
    with testbase.raises(VsValidationError):
        bare.destroy(aspects=_aspects(confirm=True))
    return


def test_destroy_reports_a_vm_it_could_not_delete() -> None:
    """
        MYT-427: a failed VM delete is raised after the sweep instead of
        destroy returning normally.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    provisioner = _provisioner(ops=ops, spec=basic_spec(with_volume=False))
    provisioner.apply(aspects=_aspects())

    def refusing_delete(*, vm_id: str, aspects: Any) -> None:
        raise RuntimeError("delete refused")

    ops.delete_vm = refusing_delete
    with testbase.raises(VsDestroyIncompleteError) as caught:
        provisioner.destroy(aspects=_aspects(confirm=True))
    assert "vsrun01-inst-a" in str(caught.exception)
    return


def test_config_tls_opt_out_reaches_the_client() -> None:
    """
        NEW-C6: VSphereVenueConfig.verify_tls (default on) reaches the
        VSphereClient built from the credential.
    """
    default_provisioner = _provisioner(ops=None)
    lab_provisioner = _provisioner(ops=None,
                                   config=_config(verify_tls=False))
    assert default_provisioner._ops.client._verify_certificate is True
    assert lab_provisioner._ops.client._verify_certificate is False
    return


def test_package_update_becomes_an_index_refresh_command() -> None:
    """
        NEW-C5: ``package_update`` (set by the Python-environment fragment)
        is expressed as a first-boot command instead of refusing the
        bootstrap; with packages listed the install command refreshes the
        index itself.
    """
    from ccai.provisioning.venues.vsphere.vsguestcustomrenderer import (
        cloud_config_to_commands
    )

    alone = cloud_config_to_commands(cloud_init={"package_update": True})
    assert len(alone) == 1
    assert "apt-get update" in alone[0]

    with_packages = cloud_config_to_commands(cloud_init={
        "package_update": True, "packages": ["python3-venv"]})
    assert len(with_packages) == 1
    assert "python3-venv" in with_packages[0]
    return
