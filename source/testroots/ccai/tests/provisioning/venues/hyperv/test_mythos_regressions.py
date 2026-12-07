"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               hyperv venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import inspect
import logging
import tempfile

from pathlib import Path
from typing import Any, Dict, List

from ccai import testbase
from ccai.errors.exceptions import SkipError

from ccai.interop.hyperv.apigroups.hostgroup import HostGroup
from ccai.interop.hyperv.apigroups.vhdxgroup import VhdxGroup
from ccai.interop.hyperv.exceptions.hypervcmdleterror import (
    HypervCmdletError
)

from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.hyperv.hvcloudinitrenderer import (
    HvCloudInitRenderer
)
from ccai.provisioning.state.provisioningstatestore import (
    ProvisioningStateStore
)
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.hyperv.hvapplystages import (
    boot_vhdx_path, cidata_iso_path, data_vhdx_path, host_name_part_problem,
    vm_folder_path
)
from ccai.provisioning.venues.hyperv.hverrors import HvValidationError
from ccai.provisioning.venues.hyperv.hvnotestranslator import (
    HvNotesTranslator
)
from ccai.provisioning.venues.hyperv.hvhostconfig import HvHostConfig
from ccai.provisioning.venues.hyperv.hvresolver import HvResolver

from ccai.provisioning.venues.hyperv.hypervcloudprovisioner import (
    HypervCloudProvisioner
)
from ccai.provisioning.venues.hyperv.hypervspec import HypervSpec

from ccai.tests.provisioning.venues.hyperv._mockclient import (
    MockHypervClient
)
from ccai.tests.provisioning.venues.hyperv._specfactory import (
    make_basic_spec, make_instance, make_keypair, make_network, make_volume,
    make_vpn_join
)
from ccai.tests.provisioning.venues.hyperv.factories import (
    FakeVpnControlPlane
)


def _venue() -> CloudVenue:
    rtnval = CloudVenue(name="hyperv-test", provider="hyperv",
                        endpoint="winrm://hv-host:5985", region="lab",
                        credential="hv-cred")
    return rtnval


def _aspects(confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid="hvrun01", confirm=confirm,
                                 verify_timeout=30.0, verify_interval=0.05)
    return rtnval


def _provisioner(*, client: Any, spec: HypervSpec,
                 vpn_control_plane: Any = None,
                 state_store: Any = None) -> HypervCloudProvisioner:
    rtnval = HypervCloudProvisioner(venue=_venue(), client=client,
                                    host_config=HvHostConfig(host="hv-host"),
                                    spec=spec,
                                    vpn_control_plane=vpn_control_plane,
                                    state_store=state_store)
    return rtnval


def _windows_spec() -> HypervSpec:
    """
        A HypervSpec with one Windows instance carrying a vpn_join (the
        SetupComplete.cmd route).
    """
    instance = make_instance(name="vm-win", image_family="windows-server",
                             vpn_join=make_vpn_join())
    rtnval = HypervSpec(networks=[make_network()],
                        keypairs=[make_keypair()], instances=[instance])
    return rtnval


class _NoHostWriteClient(MockHypervClient):
    """
        MockHypervClient shaped like interop-hyperv 1.3.0: no host-side
        file write.
    """

    def __init__(self) -> None:
        super().__init__()
        del self.host
        return


class _VhdxWithoutInject:
    """
        A vhdx API group without ``inject_file`` (interop-hyperv 1.3.0).
    """

    def __init__(self, *, inner: Any) -> None:
        self._inner = inner
        return

    def __getattr__(self, name: str) -> Any:
        if name == "inject_file":
            raise AttributeError(name)
        rtnval = getattr(self._inner, name)
        return rtnval


class _NoVhdxInjectClient(MockHypervClient):
    """
        MockHypervClient shaped like interop-hyperv 1.3.0: no VHDX file
        injection.
    """

    def __init__(self) -> None:
        super().__init__()
        self.vhdx = _VhdxWithoutInject(inner=self.vhdx)
        return


class _FailingHostWrite:
    """
        A host API group whose ``write_file`` fails the way interop-hyperv
        reports a host failure.
    """

    def write_file(self, *, path: str, content: bytes,
                   aspects: Any = None) -> None:
        raise HypervCmdletError("write_file failed: Access is denied.",
                                exit_code=1)


class _HostWithoutDelete:
    """
        A host API group shaped like interop-hyperv 1.4.0: ``write_file``
        but no ``delete_file``.
    """

    def __init__(self, *, inner: Any) -> None:
        self._inner = inner
        return

    def write_file(self, *, path: str, content: bytes,
                   aspects: Any = None) -> None:
        self._inner.write_file(path=path, content=content, aspects=aspects)
        return


class _FailingHostDelete:
    """
        A host API group whose ``write_file`` works and whose
        ``delete_file`` fails the way interop-hyperv reports a host failure
        (until ``healed`` is set).
    """

    def __init__(self, *, inner: Any) -> None:
        self._inner = inner
        self.healed = False
        self.attempts: List[str] = []
        return

    def write_file(self, *, path: str, content: bytes,
                   aspects: Any = None) -> None:
        self._inner.write_file(path=path, content=content, aspects=aspects)
        return

    def delete_file(self, *, path: str, aspects: Any = None) -> bool:
        self.attempts.append(path)
        if self.healed is True:
            return self._inner.delete_file(path=path, aspects=aspects)
        raise HypervCmdletError("delete_file failed: Access is denied.",
                                exit_code=1)


class _FailingDvdAdapters:
    """
        An adapters API group whose ``add_vm_dvd_drive`` fails; every other
        call goes to the mock.
    """

    def __init__(self, *, inner: Any) -> None:
        self._inner = inner
        return

    def __getattr__(self, name: str) -> Any:
        rtnval = getattr(self._inner, name)
        return rtnval

    def add_vm_dvd_drive(self, *, name: str, iso_path: str,
                         aspects: Any = None) -> None:
        raise HypervCmdletError("Add-VMDvdDrive failed: the device is busy.",
                                exit_code=1)


class _LogCapture(logging.Handler):
    """
        Collects the formatted records logged while attached.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: List[str] = []
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())
        return


_ISO_PATH = "C:\\ccai\\isos\\vm-app-cidata.iso"

_RESOLVER = HvResolver(image_root=HvHostConfig(host="hv-host").image_root)


class _Recorder:
    """
        Wraps one MockHypervClient API group and records every call's
        keyword arguments.
    """

    def __init__(self, *, inner: Any, log: List[Dict[str, Any]],
                 group: str) -> None:
        self._inner = inner
        self._log = log
        self._group = group
        return

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def _call(**kwargs: Any) -> Any:
            self._log.append({"call": "{}.{}".format(self._group, name),
                              "kwargs": kwargs})
            return target(**kwargs)
        return _call


def test_myt082_linux_bootstrap_without_host_write_fails_validate():
    """
        MYT-082: a client without ``host.write_file`` (older than
        interop-hyperv 1.4.0) is refused at validate, naming the missing
        method and the release that has it.
    """
    prov = _provisioner(client=_NoHostWriteClient(), spec=make_basic_spec())
    with testbase.raises(HvValidationError) as caught:
        prov.validate(aspects=_aspects())
    message = str(caught.exception)
    assert "vm-app" in message
    assert "host.write_file" in message
    assert "codecraftai-interop-hyperv 1.4.0" in message
    return


def test_myt082_windows_bootstrap_without_vhdx_inject_fails_validate():
    """
        MYT-082: a client without ``vhdx.inject_file`` is refused at validate
        for a Windows instance that needs SetupComplete.cmd.
    """
    prov = _provisioner(client=_NoVhdxInjectClient(), spec=_windows_spec(),
                        vpn_control_plane=FakeVpnControlPlane())
    with testbase.raises(HvValidationError) as caught:
        prov.validate(aspects=_aspects())
    message = str(caught.exception)
    assert "vm-win" in message
    assert "vhdx.inject_file" in message
    assert "codecraftai-interop-hyperv 1.4.0" in message
    return


def test_myt082_linux_bootstrap_validates_with_host_write():
    """
        MYT-082: with ``host.write_file`` available, a Linux instance that
        needs cidata is no longer refused at validate.
    """
    prov = _provisioner(client=MockHypervClient(), spec=make_basic_spec())
    result = prov.validate(aspects=_aspects())
    assert result.ok is True
    return


def test_myt082_windows_bootstrap_validates_with_vhdx_inject():
    """
        MYT-082: with ``vhdx.inject_file`` available, a Windows vpn_join
        instance is no longer refused at validate.
    """
    prov = _provisioner(client=MockHypervClient(), spec=_windows_spec(),
                        vpn_control_plane=FakeVpnControlPlane())
    result = prov.validate(aspects=_aspects())
    assert result.ok is True
    return


def test_myt082_venue_calls_match_interop_hyperv_file_writes():
    """
        MYT-082: the keyword-only parameters the venue passes exist on the
        real interop-hyperv HostGroup.write_file / VhdxGroup.inject_file.
    """
    expected = {
        HostGroup.write_file: ["path", "content", "aspects"],
        VhdxGroup.inject_file: ["vhdx_path", "guest_path", "content",
                                "aspects"],
    }
    for method, names in expected.items():
        params = inspect.signature(method).parameters
        for name in names:
            assert name in params, (method.__qualname__, name)
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
    return


def test_myt082_cidata_iso_is_written_before_dvd_attach_and_start():
    """
        MYT-082: the cidata ISO is written to the host first, then attached
        from the same path, and only then is the VM started.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    for group in ("host", "adapters", "vms"):
        setattr(client, group, _Recorder(inner=getattr(client, group),
                                         log=log, group=group))
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())

    order = [entry["call"] for entry in log
             if entry["call"] in ("host.write_file",
                                  "adapters.add_vm_dvd_drive",
                                  "vms.start_vm")]
    assert order == ["host.write_file", "adapters.add_vm_dvd_drive",
                     "vms.start_vm"], order
    write = [entry for entry in log if entry["call"] == "host.write_file"][0]
    dvd = [entry for entry in log
           if entry["call"] == "adapters.add_vm_dvd_drive"][0]
    assert write["kwargs"]["path"] == dvd["kwargs"]["iso_path"]
    assert write["kwargs"]["path"].endswith("vm-app-cidata.iso")
    assert isinstance(write["kwargs"]["content"], bytes)
    return


def test_myt082_windows_setupcomplete_is_injected_before_start():
    """
        MYT-082: a Windows vpn_join instance gets SetupComplete.cmd (with
        the minted auth key) injected into its boot VHDX while the VM is
        still off; no DVD drive is attached.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    for group in ("vhdx", "adapters", "vms"):
        setattr(client, group, _Recorder(inner=getattr(client, group),
                                         log=log, group=group))
    prov = _provisioner(client=client, spec=_windows_spec(),
                        vpn_control_plane=FakeVpnControlPlane())
    prov.apply(aspects=_aspects())

    order = [entry["call"] for entry in log
             if entry["call"] in ("vms.new_vm", "vhdx.inject_file",
                                  "vms.start_vm")]
    assert order == ["vms.new_vm", "vhdx.inject_file", "vms.start_vm"], order
    assert client.calls["add_vm_dvd_drive"] == 0
    injected = [key for key in client.vhdx_files]
    assert len(injected) == 1
    vhdx_path, guest_path = injected[0]
    assert vhdx_path.endswith("vm-win-boot.vhdx")
    assert guest_path == "Windows/Setup/Scripts/SetupComplete.cmd"
    body = client.vhdx_files[injected[0]].decode("utf-8")
    assert body.startswith("@echo off")
    assert "tailscale" in body
    return


def test_myt082_failed_cidata_write_removes_the_new_vm():
    """
        MYT-082: when the cidata ISO cannot be written, the host error is
        raised unchanged and the just-created VM and its boot VHDX are
        removed, so nothing half-built is adopted by the next apply.
    """
    client = MockHypervClient()
    client.host = _FailingHostWrite()
    prov = _provisioner(client=client, spec=make_basic_spec())
    with testbase.raises(HypervCmdletError) as caught:
        prov.apply(aspects=_aspects())
    assert "Access is denied" in str(caught.exception)
    assert "vm-app" not in client.vms_state
    assert [p for p in client.vhdx_state if p.endswith("-boot.vhdx")] == []
    assert client.calls["add_vm_dvd_drive"] == 0
    assert client.calls["start_vm"] == 0
    return


def test_myt082_apply_after_failed_write_recreates_and_delivers():
    """
        MYT-082: after a failed delivery, a re-apply with a working host
        write creates the VM again and attaches its cidata ISO.
    """
    client = MockHypervClient()
    working_host = client.host
    client.host = _FailingHostWrite()
    prov = _provisioner(client=client, spec=make_basic_spec())
    with testbase.raises(HypervCmdletError):
        prov.apply(aspects=_aspects())

    client.host = working_host
    result = prov.apply(aspects=_aspects())
    assert [r.name for r in result.created if r.kind == "instance"] == [
        "vm-app"]
    assert client.vms_state["vm-app"].state == "Running"
    assert [p for p in client.host_files
            if p.endswith("vm-app-cidata.iso")] != []
    return


def test_myt082_rendered_cloud_init_reaches_the_host():
    """
        MYT-082: the rendered cloud-init user-data is built into a NoCloud
        ISO that is written to the host path the DVD drive attaches.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    client.adapters = _Recorder(inner=client.adapters, log=log,
                                group="adapters")
    prov = _provisioner(client=client, spec=make_basic_spec())

    payloads: List[Any] = []
    renderer = prov._apply_stages._cloud_init
    original = renderer.build_iso

    def _capture(**kwargs: Any) -> Any:
        payload = original(**kwargs)
        payloads.append(payload)
        return payload

    renderer.build_iso = _capture
    prov.apply(aspects=_aspects())

    assert len(payloads) == 1
    user_data = payloads[0].iso_files["user-data"].encode("utf-8")
    dvd = [entry["kwargs"]["iso_path"] for entry in log
           if entry["call"] == "adapters.add_vm_dvd_drive"]
    assert len(dvd) == 1
    image = client.host_files[dvd[0]]
    assert image[16 * 2048 + 1:16 * 2048 + 6] == b"CD001"
    assert user_data in image
    return


def test_myt418_hostname_template_is_rendered():
    """
        MYT-418 (Hyper-V site): the raw hostname_template ('hv-{name}') is
        used as the guest hostname.
    """
    client = MockHypervClient()
    prov = _provisioner(client=client, spec=make_basic_spec(with_vpn=True),
                        vpn_control_plane=FakeVpnControlPlane())
    hostnames: List[str] = []
    renderer = prov._apply_stages._cloud_init
    original = renderer.build_iso

    def _capture(**kwargs: Any) -> Any:
        hostnames.append(kwargs["rendered_hostname"])
        return original(**kwargs)

    renderer.build_iso = _capture
    prov.apply(aspects=_aspects())
    assert hostnames == ["hv-vm-app"], hostnames
    return


def test_myt419_windows_vpn_setupcomplete_renders():
    """
        MYT-419: build_setupcomplete reads commandToExecute from 'settings';
        render_azure_cse puts it in 'protectedSettings' -> KeyError.
    """
    renderer = HvCloudInitRenderer()
    payload = renderer.build_setupcomplete(
        instance_name="w1", image_family="windows-server",
        vpn_join=make_vpn_join(), vpn_authkey="tskey-1",
        rendered_hostname="w1")
    assert "tskey-1" in payload.setup_complete
    return


def test_myt420_second_apply_keeps_switch_ownership():
    """
        MYT-420: apply(); apply(); destroy() leaves the switch this run
        created, because the second apply resets the in-memory lists.
    """
    client = MockHypervClient()
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())
    prov.apply(aspects=_aspects())
    prov.destroy(aspects=_aspects(confirm=True))
    assert "lab-net" not in client.switches_state, "switch leaked"
    return


def test_myt420_destroy_in_new_process_removes_switch():
    """
        MYT-420 (D42): the switch / data disk ownership is recorded in the
        run state store, so a destroy from a fresh provisioner (new
        process) removes the run's switch and disk, and a pre-existing
        switch stays.
    """
    client = MockHypervClient()
    with tempfile.TemporaryDirectory() as tmp:
        store = ProvisioningStateStore(root=Path(tmp))
        spec = make_basic_spec(with_volume=True)
        _provisioner(client=client, spec=spec, state_store=store).apply(
            aspects=_aspects())
        # A second apply from another process must not lose the record.
        _provisioner(client=client, spec=spec, state_store=store).apply(
            aspects=_aspects())
        _provisioner(client=client, spec=spec, state_store=store).destroy(
            aspects=_aspects(confirm=True))
    assert "lab-net" not in client.switches_state, "switch leaked"
    assert [p for p in client.vhdx_state if p.endswith("-data.vhdx")] == []
    return


def test_myt420_preexisting_switch_is_never_removed():
    """
        MYT-420: a switch that existed before the run is not recorded as
        owned and survives destroy.
    """
    client = MockHypervClient()
    with tempfile.TemporaryDirectory() as tmp:
        store = ProvisioningStateStore(root=Path(tmp))
        client.switches.new_switch(spec=type("S", (), {
            "name": "lab-net", "switch_type": "Internal",
            "net_adapter_name": None})(), aspects=None)
        _provisioner(client=client, spec=make_basic_spec(),
                     state_store=store).apply(aspects=_aspects())
        _provisioner(client=client, spec=make_basic_spec(),
                     state_store=store).destroy(
            aspects=_aspects(confirm=True))
    assert "lab-net" in client.switches_state
    return


def test_myt165_hyperv_inventory_covers_created_resources():
    """
        MYT-165 (Hyper-V site): apply reports a network and a volume as
        created; inventory lists only VMs, so engine VERIFY fails.
    """
    client = MockHypervClient()
    prov = _provisioner(client=client, spec=make_basic_spec(with_volume=True))
    result = prov.apply(aspects=_aspects())
    names = {r.name for r in prov.inventory(aspects=_aspects())}
    # Switches / VHDX disks carry no marker: the venue declares that its
    # inventory lists instances only, and the engine VERIFY skips the rest.
    kinds = prov.inventory_kinds()
    missing = [r.name for r in result.created
               if (kinds is None or r.kind in kinds)
               and r.name not in names]
    assert missing == [], "created but not in inventory: {}".format(missing)
    assert kinds == frozenset({"instance"})
    return


def test_myt418_destroy_deregisters_rendered_hostname():
    """
        MYT-418/595: destroy de-registers the device joined under the
        rendered hostname ('hv-vm-app'), from a fresh provisioner.
    """
    client = MockHypervClient()
    vpn = FakeVpnControlPlane()
    spec = make_basic_spec(with_vpn=True)
    _provisioner(client=client, spec=spec,
                 vpn_control_plane=vpn).apply(aspects=_aspects())
    vpn.register_device(device_id="dev-1", hostname="hv-vm-app")
    vpn.register_device(device_id="dev-other", hostname="other-host")
    _provisioner(client=client, spec=spec, vpn_control_plane=vpn).destroy(
        aspects=_aspects(confirm=True))
    assert vpn.deleted_devices == ["dev-1"]
    return


def test_myt417_foreign_same_named_vm_is_refused():
    """
        MYT-417 (D42 P2): a hand-built VM with a spec instance's name but no
        run marker (or another run's marker) is refused with
        ProvisioningOwnershipError before anything is created; it is never
        stopped or resized.
    """
    for notes in ("", HvNotesTranslator().encode(neutral_tags=None,
                                                 run_id="other-run")):
        client = MockHypervClient()
        client.seed_vm(name="vm-app", processor_count=8,
                       memory_startup_bytes=2147483648, notes=notes)
        prov = _provisioner(client=client, spec=make_basic_spec())
        with testbase.raises(ProvisioningOwnershipError):
            prov.apply(aspects=_aspects(confirm=True))
        assert client.calls["set_vm_processor"] == 0
        assert client.calls["new_switch"] == 0
        assert client.vms_state["vm-app"].processor_count == 8
    return


def test_myt082_real_host_bootstrap_delivery():
    """
        MYT-082 on a real Hyper-V host: a Linux VM boots with the cidata ISO
        written by host.write_file (hostname and SSH key applied), and a
        Windows VM runs the SetupComplete.cmd injected into its boot VHDX.
    """
    raise SkipError("Needs a real Hyper-V host (pwsh over WinRM or "
                    "OpenSSH) with Linux and sysprepped Windows parent "
                    "VHDXs; the unit suite covers delivery with a mock "
                    "client.")


def test_d49_venue_call_matches_interop_hyperv_delete_file():
    """
        D49: the keyword-only parameters the venue passes exist on the real
        interop-hyperv 1.5.0 HostGroup.delete_file.
    """
    params = inspect.signature(HostGroup.delete_file).parameters
    for name in ("path", "aspects"):
        assert name in params, name
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
    return


def test_d49_destroy_deletes_the_cidata_iso_apply_wrote():
    """
        D49: destroy deletes the cidata ISO from the path apply wrote it
        to (and attached), after the VM is removed.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    for group in ("host", "vms"):
        setattr(client, group, _Recorder(inner=getattr(client, group),
                                         log=log, group=group))
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())
    assert _ISO_PATH in client.host_files

    prov.destroy(aspects=_aspects(confirm=True))
    assert _ISO_PATH not in client.host_files
    written = [e["kwargs"]["path"] for e in log
               if e["call"] == "host.write_file"]
    deleted = [e["kwargs"]["path"] for e in log
               if e["call"] == "host.delete_file"]
    assert deleted == written == [_ISO_PATH]
    order = [e["call"] for e in log
             if e["call"] in ("vms.remove_vm", "host.delete_file")]
    assert order == ["vms.remove_vm", "host.delete_file"], order
    return


def test_d49_second_destroy_is_safe():
    """
        D49: a second destroy finds no ISO (delete_file returns False) and
        raises nothing.
    """
    client = MockHypervClient()
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())
    prov.destroy(aspects=_aspects(confirm=True))
    prov.destroy(aspects=_aspects(confirm=True))
    assert client.calls["delete_file"] == 1
    return


def test_d49_iso_delete_failure_is_reported_and_cleanup_continues():
    """
        D49: a failed ISO delete is a destroy-sweep failure: the rest of
        the teardown (boot VHDX, switch) still runs and destroy raises
        ProvisioningDestroyError naming the ISO step.
    """
    client = MockHypervClient()
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())
    client.host = _FailingHostDelete(inner=client.host)

    with testbase.raises(ProvisioningDestroyError) as caught:
        prov.destroy(aspects=_aspects(confirm=True))
    steps = [step for step, _ in caught.exception.failures]
    assert steps == ["cidata iso vm-app"], steps
    assert isinstance(caught.exception.failures[0][1], HypervCmdletError)
    assert "vm-app" not in client.vms_state
    assert [p for p in client.vhdx_state if p.endswith("-boot.vhdx")] == []
    assert "lab-net" not in client.switches_state
    return


def test_d49_destroy_rerun_deletes_the_recorded_iso_after_the_vm_is_gone():
    """
        D49: when an earlier destroy removed the VM but failed on the ISO,
        a re-run (fresh provisioner, same state store) still deletes the
        ISO from the run's ownership record.
    """
    client = MockHypervClient()
    failing = _FailingHostDelete(inner=client.host)
    with tempfile.TemporaryDirectory() as tmp:
        store = ProvisioningStateStore(root=Path(tmp))
        _provisioner(client=client, spec=make_basic_spec(),
                     state_store=store).apply(aspects=_aspects())
        client.host = failing
        with testbase.raises(ProvisioningDestroyError):
            _provisioner(client=client, spec=make_basic_spec(),
                         state_store=store).destroy(
                aspects=_aspects(confirm=True))
        assert "vm-app" not in client.vms_state
        assert _ISO_PATH in client.host_files

        failing.healed = True
        _provisioner(client=client, spec=None, state_store=store).destroy(
            aspects=_aspects(confirm=True))
    assert _ISO_PATH not in client.host_files
    return


def test_d49_recorded_iso_is_left_when_another_vm_now_has_the_name():
    """
        D49 (run ownership): a recorded ISO whose VM name now belongs to
        another run's VM is not deleted on a re-run.
    """
    client = MockHypervClient()
    failing = _FailingHostDelete(inner=client.host)
    with tempfile.TemporaryDirectory() as tmp:
        store = ProvisioningStateStore(root=Path(tmp))
        _provisioner(client=client, spec=make_basic_spec(),
                     state_store=store).apply(aspects=_aspects())
        client.host = failing
        with testbase.raises(ProvisioningDestroyError):
            _provisioner(client=client, spec=make_basic_spec(),
                         state_store=store).destroy(
                aspects=_aspects(confirm=True))
        client.seed_vm(name="vm-app", notes=HvNotesTranslator().encode(
            neutral_tags=None, run_id="other-run"))

        failing.healed = True
        failing.attempts.clear()
        _provisioner(client=client, spec=None, state_store=store).destroy(
            aspects=_aspects(confirm=True))
    assert failing.attempts == []
    assert _ISO_PATH in client.host_files
    assert "vm-app" in client.vms_state
    return


def test_d49_destroy_leaves_another_runs_iso():
    """
        D49 (run ownership): the ISO of a VM this run does not own is not
        touched by destroy.
    """
    client = MockHypervClient()
    other_iso = "C:\\ccai\\isos\\vm-other-cidata.iso"
    client.seed_vm(name="vm-other", notes=HvNotesTranslator().encode(
        neutral_tags=None, run_id="other-run"))
    client.host_files[other_iso] = b"other run's user-data"
    prov = _provisioner(client=client, spec=make_basic_spec())
    prov.apply(aspects=_aspects())
    prov.destroy(aspects=_aspects(confirm=True))
    assert other_iso in client.host_files
    assert "vm-other" in client.vms_state
    return


@testbase.parametrize("name", ["..\\evil", "a/b", "C:x", "vm\nx", "",
                               "vm*", "vm|x"])
def test_d49_cidata_iso_path_refuses_a_name_that_is_not_a_file_name(name):
    """
        D49: the ISO path is never built from a name that could leave
        iso_root.
    """
    with testbase.raises(HvValidationError):
        cidata_iso_path(resolver=_RESOLVER, host_config=HvHostConfig(
            host="hv-host"), instance_name=name)
    return


def test_d49_cidata_iso_path_is_under_iso_root():
    """
        D49: the ISO lives in iso_root as <name>-cidata.iso.
    """
    path = cidata_iso_path(resolver=_RESOLVER,
                           host_config=HvHostConfig(host="hv-host"),
                           instance_name="vm-app")
    assert path == _ISO_PATH
    return


def test_d49_destroy_never_deletes_by_an_unsafe_vm_name():
    """
        D49: an owned VM whose host-side name is not a plain file name gets
        no ISO delete and (Hyper-V names follow-up) no boot VHDX delete; each
        refusal is reported as a sweep failure.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    client.host = _Recorder(inner=client.host, log=log, group="host")
    client.vhdx = _Recorder(inner=client.vhdx, log=log, group="vhdx")
    client.seed_vm(name="..\\evil", notes=HvNotesTranslator().encode(
        neutral_tags=None, run_id="hvrun01"))
    prov = _provisioner(client=client, spec=None)
    with testbase.raises(ProvisioningDestroyError) as caught:
        prov.destroy(aspects=_aspects(confirm=True))
    steps = [step for step, _ in caught.exception.failures]
    assert steps == ["boot vhdx ..\\evil", "cidata iso ..\\evil"], steps
    assert [e for e in log if e["call"] == "host.delete_file"] == []
    assert [e for e in log if e["call"] == "vhdx.delete_vhdx"] == []
    return


def test_d49_failed_dvd_attach_deletes_the_iso():
    """
        D49: when Add-VMDvdDrive fails, the rollback removes the VM, its
        boot VHDX and the ISO just written; the attach error is raised.
    """
    client = MockHypervClient()
    client.adapters = _FailingDvdAdapters(inner=client.adapters)
    prov = _provisioner(client=client, spec=make_basic_spec())
    with testbase.raises(HypervCmdletError) as caught:
        prov.apply(aspects=_aspects())
    assert "Add-VMDvdDrive" in str(caught.exception)
    assert "vm-app" not in client.vms_state
    assert [p for p in client.vhdx_state if p.endswith("-boot.vhdx")] == []
    assert _ISO_PATH not in client.host_files
    return


def test_d49_rollback_iso_delete_failure_keeps_the_delivery_error():
    """
        D49: when the rollback cannot delete the ISO, the delivery error is
        still the one raised and the delete failure is logged.
    """
    client = MockHypervClient()
    client.adapters = _FailingDvdAdapters(inner=client.adapters)
    client.host = _FailingHostDelete(inner=client.host)
    capture = _LogCapture()
    stage_logger = logging.getLogger(
        "ccai.provisioning.venues.hyperv.hvapplystages")
    stage_logger.addHandler(capture)
    try:
        prov = _provisioner(client=client, spec=make_basic_spec())
        with testbase.raises(HypervCmdletError) as caught:
            prov.apply(aspects=_aspects())
    finally:
        stage_logger.removeHandler(capture)
    assert "Add-VMDvdDrive" in str(caught.exception)
    assert client.host.attempts == [_ISO_PATH]
    assert [m for m in capture.messages
            if "cidata ISO" in m and "Access is denied" in m] != [], \
        capture.messages
    assert "vm-app" not in client.vms_state
    return


def test_d49_windows_delivery_failure_tries_no_iso_delete():
    """
        D49: a Windows guest gets no cidata ISO, so its rollback deletes
        none.
    """
    client = MockHypervClient()
    failing = _FailingHostDelete(inner=client.host)
    client.host = failing

    def _broken_inject(**kwargs: Any) -> None:
        raise HypervCmdletError("Mount-VHD failed.", exit_code=1)

    client.vhdx.inject_file = _broken_inject
    prov = _provisioner(client=client, spec=_windows_spec(),
                        vpn_control_plane=FakeVpnControlPlane())
    with testbase.raises(HypervCmdletError):
        prov.apply(aspects=_aspects())
    assert failing.attempts == []
    assert "vm-win" not in client.vms_state
    return


def test_d49_linux_bootstrap_without_host_delete_fails_validate():
    """
        D49: a client with host.write_file but no host.delete_file (older
        than interop-hyperv 1.5.0) is refused at validate for an instance
        that gets a cidata ISO, naming the method and the release.
    """
    client = MockHypervClient()
    client.host = _HostWithoutDelete(inner=client.host)
    prov = _provisioner(client=client, spec=make_basic_spec())
    with testbase.raises(HvValidationError) as caught:
        prov.validate(aspects=_aspects())
    message = str(caught.exception)
    assert "vm-app" in message
    assert "host.delete_file" in message
    assert "codecraftai-interop-hyperv 1.5.0" in message
    return


def test_d49_real_host_cidata_iso_is_deleted():
    """
        D49 on a real Hyper-V host: destroy removes <iso_root>\\<name>-
        cidata.iso after Remove-VM; a re-run of destroy is clean; a failed
        Add-VMDvdDrive leaves no ISO behind.
    """
    raise SkipError("Needs a real Hyper-V host (pwsh over WinRM or "
                    "OpenSSH) and codecraftai-interop-hyperv 1.5.0; the "
                    "unit suite covers the deletes with a mock client.")


# ----------------------------------------------------------------------
# Hyper-V names: every host path built from a VM or volume name
# ----------------------------------------------------------------------
_UNSAFE_HOST_NAMES = ["..\\evil", "a/b", "C:x", "vm\nx", "", "vm*", "vm|x",
                      ".", "..", "vm.", "vm ", "CON", "nul", "com1.txt",
                      "LPT9"]


@testbase.parametrize("name", _UNSAFE_HOST_NAMES + [None, 3])
def test_host_name_part_problem_refuses_names_that_are_not_plain(name):
    assert host_name_part_problem(name) is not None
    return


@testbase.parametrize("name", ["vm-app", "web.01", "CONSOLE", "com10",
                               "data_vol"])
def test_host_name_part_problem_accepts_plain_names(name):
    assert host_name_part_problem(name) is None
    return


@testbase.parametrize("name", _UNSAFE_HOST_NAMES)
def test_host_paths_are_never_built_from_an_unsafe_name(name):
    """
        The boot VHDX, VM folder and data VHDX paths, like the cidata ISO
        path, refuse a name that could leave their root directory.
    """
    host_config = HvHostConfig(host="hv-host")
    for build in (lambda: boot_vhdx_path(resolver=_RESOLVER, host_config=host_config, instance_name=name),
                  lambda: vm_folder_path(resolver=_RESOLVER, host_config=host_config, instance_name=name),
                  lambda: data_vhdx_path(resolver=_RESOLVER, host_config=host_config, volume_name=name),
                  lambda: cidata_iso_path(resolver=_RESOLVER, host_config=host_config, instance_name=name)):
        with testbase.raises(HvValidationError):
            build()
    return


def test_host_paths_are_under_their_roots():
    host_config = HvHostConfig(host="hv-host")
    assert boot_vhdx_path(resolver=_RESOLVER, host_config=host_config, instance_name="vm-app") == \
        _RESOLVER._join(root=host_config.vhd_root, leaf="vm-app-boot.vhdx")
    assert vm_folder_path(resolver=_RESOLVER, host_config=host_config, instance_name="vm-app") == \
        _RESOLVER._join(root=host_config.vm_root, leaf="vm-app")
    assert data_vhdx_path(resolver=_RESOLVER, host_config=host_config, volume_name="data-vol") == \
        _RESOLVER._join(root=host_config.vhd_root, leaf="data-vol-data.vhdx")
    return


def test_validate_reports_unsafe_vm_and_volume_names_before_apply():
    """
        validate names each instance and volume whose name is not a plain
        file name part; nothing reaches the host.
    """
    client = MockHypervClient()
    spec = make_basic_spec(with_volume=True)
    spec.instances[0] = make_instance(name="..")
    spec.volumes[0] = make_volume(name="CON", attached_to="..")
    prov = _provisioner(client=client, spec=spec)
    with testbase.raises(HvValidationError) as caught:
        prov.validate(aspects=_aspects())
    text = str(caught.exception)
    assert "VM name as a host file name, and '..'" in text, text
    assert "volume name as a host file name, and 'CON'" in text, text
    assert client.vms_state == {}
    return


def test_destroy_refuses_to_delete_a_data_disk_by_an_unsafe_volume_name():
    """
        A data volume this run created whose name is not a plain file name
        part is a recorded refusal, never a delete outside vhd_root.
    """
    client = MockHypervClient()
    log: List[Dict[str, Any]] = []
    client.vhdx = _Recorder(inner=client.vhdx, log=log, group="vhdx")
    spec = make_basic_spec(with_volume=True)
    spec.volumes[0] = make_volume(name="..\\..\\Windows\\x", attached_to="vm-app")
    prov = _provisioner(client=client, spec=spec)
    prov._last_created_volumes.append(spec.volumes[0].name)
    with testbase.raises(ProvisioningDestroyError) as caught:
        prov.destroy(aspects=_aspects(confirm=True))
    steps = [step for step, _ in caught.exception.failures]
    assert "volume ..\\..\\Windows\\x" in steps, steps
    assert [e for e in log if e["call"] == "vhdx.delete_vhdx"] == []
    return
