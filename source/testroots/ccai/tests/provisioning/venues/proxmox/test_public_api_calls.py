"""
    .. module:: test_public_api_calls
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests that the Proxmox venue drives the seed ISO, VM config
               and VM firewall options through the public restclient-proxmox
               1.4.0 methods (W10, MYT-280 / NEW-C3 follow-up), including
               the task handles upload and delete return.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, List

from ccai import testbase

from ccai.errors.exceptions import HttpInternalServerError

from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.venues.proxmox.proxmoxcloudprovisioner import (
    ProxmoxCloudProvisioner
)
from ccai.provisioning.venues.proxmox.pvenaming import (
    cidata_iso_name, vm_name_for
)

from ccai.tests.provisioning.venues.proxmox._mockclient import (
    MockProxmoxClient, _MockTaskHandle
)
from ccai.tests.provisioning.venues.proxmox._specfactory import (
    basic_spec, make_credential, make_resolver
)


_RUN_ID = "testrun01"


class _RecordedTaskHandle(_MockTaskHandle):
    """
        A task handle that writes its wait into a shared event log.
    """

    def __init__(self, *, upid: str, events: List[str], label: str) -> None:
        super().__init__(upid=upid)
        self._events = events
        self._label = label
        return

    def wait(self, *, aspects: Any, raise_on_failure: bool = True) -> None:
        self._events.append("wait {}".format(self._label))
        super().wait(aspects=aspects, raise_on_failure=raise_on_failure)
        return


def _provisioner(*, venue, client, spec, output_root):
    """
        Build a ProxmoxCloudProvisioner over a mock client.
    """
    rtnval = ProxmoxCloudProvisioner(venue=venue, credential=make_credential(),
                                     client=client, spec=spec,
                                     resolver=make_resolver(),
                                     output_root=output_root)
    return rtnval


def _seed_volid() -> str:
    """
        The volume id of the basic spec VM's seed ISO on ``local``.
    """
    name = cidata_iso_name(vm_name=vm_name_for(spec_name="node",
                                               run_id=_RUN_ID))
    rtnval = "local:iso/{}".format(name)
    return rtnval


def test_seed_upload_task_is_waited_before_the_iso_is_attached(
        venue, aspects, tmp_path) -> None:
    """
        upload_iso returns the import task's handle; the venue waits on it
        before it attaches the ISO with update_vm_config.
    """
    client = MockProxmoxClient()
    events: List[str] = []
    handles: List[_RecordedTaskHandle] = []
    real_upload = client.storage.upload_iso
    real_update = client.qemu.update_vm_config

    def upload_with_task(**kwargs):
        real_upload(**kwargs)
        events.append("upload {}".format(kwargs["filename"]))
        handle = _RecordedTaskHandle(upid=client.next_upid(), events=events,
                                     label="upload")
        handles.append(handle)
        return handle

    def recording_update(**kwargs):
        events.append("config {}".format(sorted(kwargs["changes"])))
        real_update(**kwargs)
        return

    client.storage.upload_iso = upload_with_task
    client.qemu.update_vm_config = recording_update
    _provisioner(venue=venue, client=client, spec=basic_spec(),
                 output_root=str(tmp_path)).apply(aspects=aspects)

    assert len(handles) == 1
    assert handles[0].wait_calls == 1
    upload_at = events.index("upload {}".format(_seed_volid().split("/")[1]))
    attach_at = events.index("config ['ide2']")
    assert upload_at < events.index("wait upload") < attach_at
    return


def test_seed_iso_is_attached_by_its_volume_id(venue, aspects,
                                               tmp_path) -> None:
    """
        The venue builds the ``<storage>:iso/<filename>`` volume id itself
        (upload_iso returns a task handle, not the volid).
    """
    client = MockProxmoxClient()
    _provisioner(venue=venue, client=client, spec=basic_spec(),
                 output_root=str(tmp_path)).apply(aspects=aspects)

    vmid = list(client.vms_state)[0]
    assert client.vm_config[vmid]["ide2"] == \
        "{},media=cdrom".format(_seed_volid())
    return


def test_seed_delete_task_is_waited(venue, aspects, confirm_aspects,
                                    tmp_path) -> None:
    """
        delete_volume returns the delete task's handle; destroy waits on it.
    """
    client = MockProxmoxClient()
    provisioner = _provisioner(venue=venue, client=client, spec=basic_spec(),
                               output_root=str(tmp_path))
    provisioner.apply(aspects=aspects)

    events: List[str] = []
    handles: List[_RecordedTaskHandle] = []
    deleted: List[str] = []
    real_delete = client.storage.delete_volume

    def delete_with_task(**kwargs):
        real_delete(**kwargs)
        deleted.append(kwargs["volid"])
        handle = _RecordedTaskHandle(upid=client.next_upid(), events=events,
                                     label="delete")
        handles.append(handle)
        return handle

    client.storage.delete_volume = delete_with_task
    provisioner.destroy(aspects=confirm_aspects)

    assert deleted == [_seed_volid()]
    assert [handle.wait_calls for handle in handles] == [1]
    assert client.iso_state["local"] == {}
    return


def test_absent_seed_iso_is_not_deleted(venue, aspects, tmp_path) -> None:
    """
        The storage is listed (content='iso') before a delete, so a seed
        ISO that is already gone never reaches delete_volume, which raises
        for a missing volume.
    """
    client = MockProxmoxClient()
    listed: List[Any] = []
    real_list = client.storage.list_storage_content

    def recording_list(**kwargs):
        listed.append(kwargs.get("content", None))
        rtnval = real_list(**kwargs)
        return rtnval

    def refusing_delete(**kwargs):
        raise AssertionError("delete_volume called for an absent ISO")

    client.storage.list_storage_content = recording_list
    client.storage.delete_volume = refusing_delete
    stages = _provisioner(venue=venue, client=client, spec=basic_spec(),
                          output_root=str(tmp_path))._apply_stages

    deleted = stages.delete_seed_iso(
        node_name="pve-node-1",
        venue_name=vm_name_for(spec_name="node", run_id=_RUN_ID),
        aspects=aspects)

    assert deleted is False
    assert listed == ["iso"]
    return


def test_failed_seed_upload_raises_the_http_error(venue, aspects,
                                                  tmp_path) -> None:
    """
        A refused upload raises the restclient's HTTP error, as the raw call
        did, and the clone is rolled back.
    """
    client = MockProxmoxClient()
    client.fail_raw = "/upload"
    with testbase.raises(HttpInternalServerError):
        _provisioner(venue=venue, client=client, spec=basic_spec(),
                     output_root=str(tmp_path)).apply(aspects=aspects)
    assert client.vms_state == {}
    return


def test_firewall_options_use_the_public_method(venue, aspects,
                                                tmp_path) -> None:
    """
        A VM with a security group gets its firewall options through
        FirewallGroup.set_vm_firewall_options.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(
        name="web", network=spec.networks[0].name,
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=22,
                                        to_port=22,
                                        source_cidrs=["10.0.0.0/8"])],
        egress_rules=[]))
    spec.instances[0].security_groups = ["web"]

    client = MockProxmoxClient()
    calls: List[Any] = []
    real_set = client.firewall.set_vm_firewall_options

    def recording_set(**kwargs):
        calls.append((kwargs["vmid"], dict(kwargs["options"])))
        real_set(**kwargs)
        return

    client.firewall.set_vm_firewall_options = recording_set
    _provisioner(venue=venue, client=client, spec=spec,
                 output_root=str(tmp_path)).apply(aspects=aspects)

    vmid = list(client.vms_state)[0]
    assert calls == [(vmid, {"enable": 1, "policy_in": "DROP",
                             "policy_out": "ACCEPT"})]
    return


def test_nic_config_is_read_and_written_through_qemu_methods(
        venue, aspects, tmp_path) -> None:
    """
        net0 is read with QemuGroup.get_vm_config and written with
        QemuGroup.update_vm_config (PUT), as the raw calls did.
    """
    client = MockProxmoxClient()
    reads: List[int] = []
    writes: List[Any] = []
    real_get = client.qemu.get_vm_config
    real_update = client.qemu.update_vm_config

    def recording_get(**kwargs):
        reads.append(kwargs["vmid"])
        rtnval = real_get(**kwargs)
        return rtnval

    def recording_update(**kwargs):
        writes.append(sorted(kwargs["changes"]))
        real_update(**kwargs)
        return

    client.qemu.get_vm_config = recording_get
    client.qemu.update_vm_config = recording_update
    _provisioner(venue=venue, client=client, spec=basic_spec(),
                 output_root=str(tmp_path)).apply(aspects=aspects)

    vmid = list(client.vms_state)[0]
    assert reads == [vmid]
    assert ["net0"] in writes
    assert ("PUT", "/api2/json/nodes/pve-node-1/qemu/{}/config".format(
        vmid)) in client.raw_calls
    return
