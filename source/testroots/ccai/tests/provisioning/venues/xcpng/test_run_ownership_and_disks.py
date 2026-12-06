"""
    .. module:: test_run_ownership_and_disks
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for XCP-ng run-scoped VM names, run-checked
               adoption (MYT-603) and run-only disk teardown (MYT-604).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase
from ccai.errors.exceptions import SkipError

from ccai.interop.xen.model.xenstoragerepository import (
    XenStorageRepository
)
from ccai.interop.xen.model.xenvbd import XenVbd
from ccai.interop.xen.model.xenvdi import XenVdi
from ccai.interop.xen.model.xenvm import XenVm

from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.xcpng.xcpngcloudprovisioner import (
    XcpngCloudProvisioner
)
from ccai.provisioning.venues.xcpng.xendestroystages import XenDestroyStages
from ccai.provisioning.venues.xcpng.xennaming import (
    legacy_vm_name_for, run_vdi_description, vm_name_for, volume_name_for
)
from ccai.provisioning.venues.xcpng.xentagtranslator import RUN_ID_KEY

from ccai.tests.provisioning.venues.xcpng._mockclient import MockXenClient
from ccai.tests.provisioning.venues.xcpng._specfactory import basic_spec


_RUN_ID = "testrun01"


def _provisioner(*, venue, client, spec):
    """
        Build an XcpngCloudProvisioner over a mock client.
    """
    rtnval = XcpngCloudProvisioner(venue=venue, client=client, spec=spec,
                                   vpn_control_plane=None,
                                   output_root=".output")
    return rtnval


def _seed_vm(*, client, uuid, name_label, run_id, vcpus=2,
             memory=4 * 1024 * 1024 * 1024):
    """
        Put a live VM straight into the mock client.
    """
    client.vms[uuid] = XenVm(
        uuid=uuid, name_label=name_label, power_state="Running",
        vcpus_max=vcpus, memory_static_max=memory,
        other_config={RUN_ID_KEY: run_id} if run_id else {})
    return


def test_default_run_ids_do_not_collide() -> None:
    """
        MYT-603: venues 'lab-a' and 'lab-b' (default run ids) do not share
        VM name_labels.
    """
    assert vm_name_for(spec_name="node", run_id="xcpng-lab-a") != \
        vm_name_for(spec_name="node", run_id="xcpng-lab-b")
    return


def test_apply_ignores_another_runs_vm_with_the_legacy_name(
        venue, aspects) -> None:
    """
        MYT-603: a VM named like this run's legacy name but stamped with
        another run's id is neither adopted nor recreated.
    """
    client = MockXenClient()
    _seed_vm(client=client, uuid="vm-other",
             name_label=legacy_vm_name_for(spec_name="worker",
                                           run_id=_RUN_ID),
             run_id="testrun01-other", vcpus=64)
    _provisioner(venue=venue, client=client,
                 spec=basic_spec()).apply(aspects=aspects)

    assert "vm-other" in client.vms
    assert client.vms["vm-other"].vcpus_max == 64
    assert client.clone_calls == 1
    return


def test_apply_refuses_a_same_named_vm_of_another_run(venue, aspects) -> None:
    """
        MYT-603 (D42 P2): a VM with this run's name but another run's id is
        never adopted; apply raises.
    """
    client = MockXenClient()
    _seed_vm(client=client, uuid="vm-squat",
             name_label=vm_name_for(spec_name="worker", run_id=_RUN_ID),
             run_id="someone-else")
    with testbase.raises(ProvisioningOwnershipError):
        _provisioner(venue=venue, client=client,
                     spec=basic_spec()).apply(aspects=aspects)
    assert client.clone_calls == 0
    return


def test_legacy_named_vm_of_this_run_is_adopted(venue, aspects) -> None:
    """
        MYT-603 (D42 P1): a VM under the legacy name carrying this run's id
        is still this run's VM.
    """
    client = MockXenClient()
    seeded = _provisioner(venue=venue, client=MockXenClient(),
                          spec=basic_spec())
    seeded.apply(aspects=aspects)
    template = list(seeded._client.vms.values())[0]
    _seed_vm(client=client, uuid="vm-legacy",
             name_label=legacy_vm_name_for(spec_name="worker",
                                           run_id=_RUN_ID),
             run_id=_RUN_ID, vcpus=template.vcpus_max,
             memory=template.memory_static_max)

    result = _provisioner(venue=venue, client=client,
                          spec=basic_spec()).apply(aspects=aspects)
    assert "worker" in result.skipped
    assert client.clone_calls == 0
    return


def _disk_fixture():
    """
        A run VM with a cloned root disk, a run data disk, a foreign data
        disk and a shared ISO in its CD drive.
    """
    client = MockXenClient()
    client.srs["sr-iso"] = XenStorageRepository(
        uuid="sr-iso", name_label="ISO library", type="iso",
        physical_size=0, physical_utilisation=0, shared=True)
    vdis = [
        XenVdi(uuid="vdi-root", name_label="Ubuntu 22.04 root",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-data", name_label=volume_name_for(
                   spec_name="data", run_id=_RUN_ID),
               name_description=run_vdi_description(run_id=_RUN_ID),
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-foreign", name_label="operator-scratch",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-iso", name_label="guest-tools.iso",
               sr_uuid="sr-iso"),
    ]
    for vdi in vdis:
        client.vdis[vdi.uuid] = vdi
    vbds = [
        XenVbd(uuid="vbd-0", vm_uuid="vm-1", vdi_uuid="vdi-root",
               userdevice="0", bootable=True),
        XenVbd(uuid="vbd-1", vm_uuid="vm-1", vdi_uuid="vdi-data",
               userdevice="1", bootable=False),
        XenVbd(uuid="vbd-2", vm_uuid="vm-1", vdi_uuid="vdi-foreign",
               userdevice="2", bootable=False),
        XenVbd(uuid="vbd-3", vm_uuid="vm-1", vdi_uuid="vdi-iso",
               userdevice="3", bootable=False),
    ]
    for vbd in vbds:
        client.vbds[vbd.uuid] = vbd
    _seed_vm(client=client, uuid="vm-1",
             name_label=vm_name_for(spec_name="worker", run_id=_RUN_ID),
             run_id=_RUN_ID)
    rtnval = client
    return rtnval


def test_teardown_deletes_the_run_disks_only() -> None:
    """
        MYT-604: the cloned root disk and the run's data disk are deleted;
        a shared ISO and a disk the run did not create are kept.
    """
    client = _disk_fixture()
    XenDestroyStages(client=client).destroy(
        spec=basic_spec(with_volume=True), run_id=_RUN_ID, vpn_records=[],
        vpn_control_plane=None, aspects=None)

    assert "vm-1" not in client.vms
    assert sorted(client.vdis) == ["vdi-foreign", "vdi-iso"]
    return


def test_teardown_without_spec_uses_the_run_description() -> None:
    """
        MYT-604: with no spec the run's data disk is still recognised by
        the run's VDI description.
    """
    client = _disk_fixture()
    XenDestroyStages(client=client).destroy(
        spec=None, run_id=_RUN_ID, vpn_records=[], vpn_control_plane=None,
        aspects=None)
    assert sorted(client.vdis) == ["vdi-foreign", "vdi-iso"]
    return


class _NoSrListClient(MockXenClient):
    """
        MockXenClient whose Sr group must not be consulted: with typed VBD
        records the teardown no longer infers CDs from the ISO SR.
    """

    @property
    def Sr(self):
        raise AssertionError("Sr.list consulted although every VBD is typed")


def _typed_disk_fixture(client):
    """
        A run VM whose VBD records carry their XAPI type (interop-xen
        1.4.0): a root disk at userdevice "0" that the template did not
        flag bootable, a run data disk, a foreign data disk, a CD drive
        whose ISO VDI sits in an ordinary SR, a floppy, and a CD drive
        flagged bootable.
    """
    vdis = [
        XenVdi(uuid="vdi-root", name_label="Ubuntu 22.04 root",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-data", name_label=volume_name_for(
                   spec_name="data", run_id=_RUN_ID),
               name_description=run_vdi_description(run_id=_RUN_ID),
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-foreign", name_label="operator-scratch",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-cd", name_label="guest-tools.iso",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-floppy", name_label="drivers.img",
               sr_uuid="sr-shared"),
        XenVdi(uuid="vdi-bootcd", name_label="installer.iso",
               sr_uuid="sr-shared"),
    ]
    for vdi in vdis:
        client.vdis[vdi.uuid] = vdi
    vbds = [
        XenVbd(uuid="vbd-0", vm_uuid="vm-1", vdi_uuid="vdi-root",
               userdevice="0", bootable=False, type="Disk"),
        XenVbd(uuid="vbd-1", vm_uuid="vm-1", vdi_uuid="vdi-data",
               userdevice="1", bootable=False, type="Disk"),
        XenVbd(uuid="vbd-2", vm_uuid="vm-1", vdi_uuid="vdi-foreign",
               userdevice="2", bootable=False, type="Disk"),
        XenVbd(uuid="vbd-3", vm_uuid="vm-1", vdi_uuid="vdi-cd",
               userdevice="3", bootable=False, type="CD"),
        XenVbd(uuid="vbd-4", vm_uuid="vm-1", vdi_uuid="vdi-floppy",
               userdevice="4", bootable=False, type="Floppy"),
        XenVbd(uuid="vbd-5", vm_uuid="vm-1", vdi_uuid="vdi-bootcd",
               userdevice="5", bootable=True, type="CD"),
    ]
    for vbd in vbds:
        client.vbds[vbd.uuid] = vbd
    _seed_vm(client=client, uuid="vm-1",
             name_label=vm_name_for(spec_name="worker", run_id=_RUN_ID),
             run_id=_RUN_ID)
    return client


def test_teardown_typed_vbds_delete_root_and_run_data_disks() -> None:
    """
        MYT-604: with typed VBDs the root disk (userdevice "0", even when
        not flagged bootable) and the run's data disk are deleted; CD and
        floppy VDIs (even a bootable CD) and a foreign disk are kept.
    """
    client = _typed_disk_fixture(MockXenClient())
    XenDestroyStages(client=client).destroy(
        spec=basic_spec(with_volume=True), run_id=_RUN_ID, vpn_records=[],
        vpn_control_plane=None, aspects=None)
    assert "vm-1" not in client.vms
    assert sorted(client.vdis) == ["vdi-bootcd", "vdi-cd", "vdi-floppy",
                                   "vdi-foreign"]
    return


def test_teardown_typed_vbds_do_not_consult_the_iso_sr() -> None:
    """
        MYT-604: the ISO-SR inference is only for untyped records; typed
        VBDs are decided by their type alone.
    """
    client = _typed_disk_fixture(_NoSrListClient())
    XenDestroyStages(client=client).destroy(
        spec=None, run_id=_RUN_ID, vpn_records=[], vpn_control_plane=None,
        aspects=None)
    assert sorted(client.vdis) == ["vdi-bootcd", "vdi-cd", "vdi-floppy",
                                   "vdi-foreign"]
    return


def test_teardown_typed_bootable_disk_is_the_root_disk() -> None:
    """
        MYT-604: a Disk VBD flagged bootable at another userdevice is the
        cloned root disk and is deleted.
    """
    client = MockXenClient()
    client.vdis["vdi-root"] = XenVdi(uuid="vdi-root", name_label="root",
                                     sr_uuid="sr-shared")
    client.vbds["vbd-0"] = XenVbd(uuid="vbd-0", vm_uuid="vm-1",
                                  vdi_uuid="vdi-root", userdevice="xvda",
                                  bootable=True, type="Disk")
    _seed_vm(client=client, uuid="vm-1",
             name_label=vm_name_for(spec_name="worker", run_id=_RUN_ID),
             run_id=_RUN_ID)
    XenDestroyStages(client=client).destroy(
        spec=None, run_id=_RUN_ID, vpn_records=[], vpn_control_plane=None,
        aspects=None)
    assert "vdi-root" not in client.vdis
    return


def test_myt604_real_host_teardown_by_vbd_type() -> None:
    """
        MYT-604 on a real XCP-ng host: destroy removes the cloned root VDI
        (type Disk, userdevice "0") and keeps the template's CD drive ISO.
    """
    raise SkipError("Needs a real XCP-ng host and a template with a CD "
                    "drive; the unit suite covers typed VBD records with a "
                    "mock client.")
