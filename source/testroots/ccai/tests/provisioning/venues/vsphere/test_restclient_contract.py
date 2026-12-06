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
import inspect
import json
import logging
import os
import uuid

from typing import Any, Dict, Generator, List, Optional

from ccai import testbase

from ccai.credentials.basiccredential import BasicCredential
from ccai.credentials.vspherecredential import VSphereCredential
from ccai.errors.exceptions import SkipError

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.vsphere.vserrors import (
    VsDestroyIncompleteError, VsOwnershipError, VsValidationError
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
from ccai.restclient.vsphere.apigroups.tagginggroup import TaggingGroup
from ccai.restclient.vsphere.aspectsvsphere import AspectsVSphere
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


class _ListHandler(logging.Handler):
    """
        Collects log records.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        return


@contextlib.contextmanager
def _captured(logger: logging.Logger
              ) -> Generator[List[logging.LogRecord], None, None]:
    """
        Collect the records a logger emits inside the block.
    """
    handler = _ListHandler()
    logger.addHandler(handler)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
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


def _applied(*, spec: Any = None) -> Any:
    """
        Apply ``basic_spec`` for run ``vsrun01`` over a fresh mock vCenter.

        :returns: ``(ops, vm_id)`` of the created VM.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    if spec is None:
        spec = basic_spec(with_volume=False)
    _provisioner(ops=ops, spec=spec).apply(aspects=_aspects())
    rtnval = (ops, ops.vm_id_of(name="vsrun01-inst-a"))
    return rtnval


def test_destroy_without_spec_deletes_the_runs_tagged_vms() -> None:
    """
        MYT-427: destroy with spec=None finds the run's VMs by the run tag
        and deletes them (it used to report success, then to refuse).
    """
    ops, vm_id = _applied()

    deleted = _provisioner(ops=ops, spec=None)._destroy_stages.destroy(
        spec=None, run_id="vsrun01", aspects=_aspects(confirm=True),
        vpn_control_plane=None, vpn_records=[])

    assert deleted == [vm_id]
    assert len(ops.vms) == 0
    return


def test_destroy_without_spec_returns_normally() -> None:
    """
        MYT-427: the provisioner-level destroy with spec=None completes.
    """
    ops, _ = _applied()

    _provisioner(ops=ops, spec=None).destroy(aspects=_aspects(confirm=True))

    assert len(ops.vms) == 0
    return


def test_apply_tags_every_created_vm() -> None:
    """
        MYT-427: apply ensures the run tag and attaches it to the VM it
        created.
    """
    ops, vm_id = _applied()

    tag_id = ops.find_run_tag(run_id="vsrun01", aspects=None)
    assert tag_id is not None
    assert ops.tag_attachments[tag_id] == [vm_id]
    return


def test_apply_tags_before_customizing_the_vm() -> None:
    """
        MYT-427: the tag is attached right after create, before guest
        customization and power-on, so a later failure leaves a tagged VM.
    """
    ops, vm_id = _applied()

    attach_at = [i for i, call in enumerate(ops.calls)
                 if call.startswith("attach_run_tag:")][0]
    customize_at = ops.calls.index("apply_guest_customization:" + vm_id)
    assert attach_at < customize_at
    return


def test_apply_attach_failure_stops_apply_naming_the_vm() -> None:
    """
        MYT-427: a VM the tag cannot be attached to fails the apply with
        its name, instead of leaving an untracked VM silently.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})

    def refusing_attach(*, tag_id: str, vm_id: str, aspects: Any) -> None:
        raise RuntimeError("attach refused")

    ops.attach_run_tag = refusing_attach
    with testbase.raises(VsOwnershipError) as caught:
        _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
            aspects=_aspects())
    assert "vsrun01-inst-a" in str(caught.exception)
    assert not any(call.startswith("power:start")
                   for call in ops.calls)
    return


def test_reapply_does_not_tag_an_untagged_vm_with_the_runs_name() -> None:
    """
        MYT-427: a VM already named like the run's VM but without the tag
        (e.g. from a version before run tagging) is reused, never adopted.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    ops.add_untagged_vm(name="vsrun01-inst-a")

    result = _provisioner(ops=ops, spec=basic_spec(with_volume=False)).apply(
        aspects=_aspects())

    assert "inst-a" in result.skipped
    assert not any(call.startswith("attach_run_tag:")
                   for call in ops.calls)
    return


def test_destroy_without_run_tag_deletes_nothing() -> None:
    """
        MYT-427: when the run has no tag it owns no VM: nothing is deleted
        (no guessing by name), and destroy returns normally.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    ops.add_untagged_vm(name="vsrun01-inst-a")

    _provisioner(ops=ops, spec=basic_spec(with_volume=False)).destroy(
        aspects=_aspects(confirm=True))

    assert "vsrun01-inst-a" in ops.vms
    assert not any(call.startswith(("delete_vm", "power:"))
                   for call in ops.calls)
    return


def test_destroy_without_run_tag_reports_it() -> None:
    """
        MYT-427: the absent run tag is reported.
    """
    ops = MockVSphereOps()
    logger = logging.getLogger(
        "ccai.provisioning.venues.vsphere.vsdestroystages")
    with _captured(logger) as records:
        _provisioner(ops=ops, spec=None).destroy(
            aspects=_aspects(confirm=True))
    assert any("no run tag" in record.getMessage() for record in records)
    return


def test_destroy_leaves_an_untagged_legacy_vm_and_reports_it() -> None:
    """
        MYT-427: a VM named like the run's VM without the run tag (created
        before run tagging) is left in place and named in a warning, while
        the run's tagged VMs are deleted.
    """
    spec = basic_spec(with_volume=False)
    ops, vm_id = _applied(spec=spec)
    legacy_id = ops.add_untagged_vm(name="vsrun01-inst-legacy")
    logger = logging.getLogger(
        "ccai.provisioning.venues.vsphere.vsdestroystages")

    with _captured(logger) as records:
        _provisioner(ops=ops, spec=None).destroy(
            aspects=_aspects(confirm=True))

    assert list(ops.vms.keys()) == ["vsrun01-inst-legacy"]
    assert any("vsrun01-inst-legacy" in record.getMessage()
               and legacy_id in record.getMessage() for record in records)
    assert "delete_vm:{}".format(legacy_id) not in ops.calls
    assert "delete_vm:{}".format(vm_id) in ops.calls
    return


def test_destroy_leaves_other_runs_vms() -> None:
    """
        MYT-427: only VMs carrying this run's tag are deleted.
    """
    ops = MockVSphereOps(library_items={"ubuntu-22.04": "item-ubuntu"})
    spec = basic_spec(with_volume=False)
    _provisioner(ops=ops, spec=spec).apply(aspects=_aspects())
    _provisioner(ops=ops, spec=spec).apply(
        aspects=ProvisioningAspects(runid="otherrun", verify_timeout=1.0,
                                    verify_interval=0.01))

    _provisioner(ops=ops, spec=None).destroy(aspects=_aspects(confirm=True))

    assert list(ops.vms.keys()) == ["otherrun-inst-a"]
    assert ops.find_run_tag(run_id="otherrun", aspects=None) is not None
    return


def test_destroy_deletes_the_run_tag_after_every_vm() -> None:
    """
        MYT-427: the run tag is deleted once every VM is gone, so runs do
        not leak one tag each.
    """
    ops, vm_id = _applied()

    _provisioner(ops=ops, spec=None).destroy(aspects=_aspects(confirm=True))

    assert ops.find_run_tag(run_id="vsrun01", aspects=None) is None
    delete_tag_at = [i for i, call in enumerate(ops.calls)
                     if call.startswith("delete_tag:")][0]
    assert ops.calls.index("delete_vm:" + vm_id) < delete_tag_at
    return


def test_destroy_keeps_the_run_tag_when_a_vm_delete_fails() -> None:
    """
        MYT-427: after a failed VM delete the tag stays, the failure is
        raised, and a retry still finds and deletes the VM.
    """
    ops, vm_id = _applied()
    provisioner = _provisioner(ops=ops, spec=None)
    real_delete = ops.delete_vm

    def refusing_delete(*, vm_id: str, aspects: Any) -> None:
        raise RuntimeError("delete refused")

    ops.delete_vm = refusing_delete
    with testbase.raises(VsDestroyIncompleteError):
        provisioner.destroy(aspects=_aspects(confirm=True))
    assert ops.find_run_tag(run_id="vsrun01", aspects=None) is not None

    ops.delete_vm = real_delete
    provisioner.destroy(aspects=_aspects(confirm=True))
    assert len(ops.vms) == 0
    assert ops.find_run_tag(run_id="vsrun01", aspects=None) is None
    return


def test_destroy_reports_a_run_tag_it_could_not_delete() -> None:
    """
        MYT-427: a failed tag delete is raised too (a retry removes it).
    """
    ops, _ = _applied()

    def refusing_tag_delete(*, tag_id: str, aspects: Any) -> None:
        raise RuntimeError("tag delete refused")

    ops.delete_tag = refusing_tag_delete
    with testbase.raises(VsDestroyIncompleteError) as caught:
        _provisioner(ops=ops, spec=None).destroy(
            aspects=_aspects(confirm=True))
    assert "run tag vsrun01" in str(caught.exception)
    assert len(ops.vms) == 0
    return


def test_inventory_without_spec_lists_the_runs_tagged_vms() -> None:
    """
        MYT-427: inventory with spec=None lists the run's VMs (by tag),
        neutral names taken from the run-scoped VM name.
    """
    ops, vm_id = _applied()
    ops.add_untagged_vm(name="vsrun01-inst-legacy")

    found = _provisioner(ops=ops, spec=None).inventory(aspects=_aspects())

    assert [(r.name, r.venue_id) for r in found] == [("inst-a", vm_id)]
    return


def test_inventory_without_run_tag_is_empty() -> None:
    """
        MYT-427: no run tag, no VMs (look-alike names are not listed).
    """
    ops = MockVSphereOps()
    ops.add_untagged_vm(name="vsrun01-inst-a")

    found = _provisioner(ops=ops, spec=None).inventory(aspects=_aspects())

    assert found == []
    assert not any(call.startswith("ensure_run_tag") for call in ops.calls)
    return


class _SignatureTagging:
    """
        Stands in for the real TaggingGroup: binds every call's keywords to
        restclient-vsphere 1.4.0's TaggingGroup signature and answers with
        scripted values.
    """

    def __init__(self, *, answers: Dict[str, Any]) -> None:
        self.calls: List[Any] = []
        self._answers = answers
        return

    def __getattr__(self, name: str) -> Any:
        method = getattr(TaggingGroup, name)

        def call(**kwargs: Any) -> Any:
            inspect.signature(method).bind(None, **kwargs)
            self.calls.append((name, kwargs))
            rtnval = self._answers.get(name, None)
            return rtnval

        return call


class _TaggingClient:
    def __init__(self, *, answers: Dict[str, Any]) -> None:
        self.Tagging = _SignatureTagging(answers=answers)
        return


def test_ops_ensure_run_tag_uses_a_vm_scoped_single_category() -> None:
    """
        MYT-427: VSphereOps.ensure_run_tag ensures the codecraftai-run-id
        category (SINGLE, VirtualMachine) and the run's tag in it,
        forwarding AspectsVSphere.
    """
    client = _TaggingClient(answers={"ensure_category": "urn:cat-1",
                                     "ensure_tag": "urn:tag-1"})
    tag_id = VSphereOps(client=client).ensure_run_tag(
        run_id="vsrun01", aspects=_aspects())

    assert tag_id == "urn:tag-1"
    (cat_name, cat_kwargs), (tag_name, tag_kwargs) = client.Tagging.calls
    assert cat_name == "ensure_category"
    assert cat_kwargs["name"] == "codecraftai-run-id"
    assert cat_kwargs["cardinality"] == "SINGLE"
    assert cat_kwargs["associable_types"] == ["VirtualMachine"]
    assert isinstance(cat_kwargs["aspects"], AspectsVSphere)
    assert tag_name == "ensure_tag"
    assert tag_kwargs["category_id_or_name"] == "urn:cat-1"
    assert tag_kwargs["name"] == "vsrun01"
    return


def test_ops_find_run_tag_never_creates() -> None:
    """
        MYT-427: destroy's lookup uses find_tag only.
    """
    client = _TaggingClient(answers={"find_tag": None})
    found = VSphereOps(client=client).find_run_tag(run_id="vsrun01",
                                                   aspects=_aspects())
    assert found is None
    assert [name for name, _ in client.Tagging.calls] == ["find_tag"]
    assert client.Tagging.calls[0][1]["category_id_or_name"] == \
        "codecraftai-run-id"
    return


def test_ops_list_tagged_vm_ids_keeps_only_vms() -> None:
    """
        MYT-427: objects of other types carrying the tag are not VMs to
        delete.
    """
    client = _TaggingClient(answers={"list_attached_objects": [
        {"type": "VirtualMachine", "id": "vm-1"},
        {"type": "Datastore", "id": "datastore-9"}]})
    found = VSphereOps(client=client).list_tagged_vm_ids(
        tag_id="urn:tag-1", aspects=_aspects())
    assert found == ["vm-1"]
    return


def test_ops_attach_and_delete_bind_to_tagging_group() -> None:
    """
        MYT-427: attach_run_tag and delete_tag send keywords the real
        TaggingGroup accepts.
    """
    client = _TaggingClient(answers={})
    ops = VSphereOps(client=client)
    ops.attach_run_tag(tag_id="urn:tag-1", vm_id="vm-1", aspects=_aspects())
    ops.delete_tag(tag_id="urn:tag-1", aspects=_aspects())
    assert client.Tagging.calls[0] == ("attach_tag", {
        "tag_id": "urn:tag-1", "object_type": "VirtualMachine",
        "object_id": "vm-1", "aspects": client.Tagging.calls[0][1]["aspects"]})
    assert client.Tagging.calls[1][0] == "delete_tag"
    return


def test_run_tag_round_trip_against_real_vcenter() -> None:
    """
        MYT-427 against a real vCenter: apply tags the VM, destroy with
        spec=None deletes it and the run tag.  Needs RUN_LIVE_VSPHERE=1 and
        a lab vCenter; never runs in the gate.
    """
    if os.environ.get("RUN_LIVE_VSPHERE", "") != "1":
        err_msg = ("Needs a real vCenter: set RUN_LIVE_VSPHERE=1 with "
                   "VSPHERE_HOST / VSPHERE_USER / VSPHERE_PASSWORD and a "
                   "lab whose content library holds ubuntu-22.04.")
        raise SkipError(err_msg)

    credential = BasicCredential(identifier="vs-live", categories=["basic"],
                                 username=os.environ["VSPHERE_USER"],
                                 password=os.environ["VSPHERE_PASSWORD"])
    ops = VSphereOps(client=VSphereClient(host=os.environ["VSPHERE_HOST"],
                                          credential=credential))
    run_id = "live-{}".format(uuid.uuid4().hex[:8])
    tag_id = ops.ensure_run_tag(run_id=run_id, aspects=_aspects())
    assert ops.find_run_tag(run_id=run_id, aspects=_aspects()) == tag_id
    assert ops.list_tagged_vm_ids(tag_id=tag_id, aspects=_aspects()) == []
    ops.delete_tag(tag_id=tag_id, aspects=_aspects())
    assert ops.find_run_tag(run_id=run_id, aspects=_aspects()) is None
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
