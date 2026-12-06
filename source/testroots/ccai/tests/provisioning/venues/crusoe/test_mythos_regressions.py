"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               crusoe venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import json

from typing import Any, Dict, List

from ccai import testbase
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)

from ccai.credentials.crusoeapikeycredential import CrusoeApiKeyCredential
from ccai.restclient.crusoe.crusoeclient import CrusoeClient

from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.crusoe.crusoecloudprovisioner import (
    CrusoeCloudProvisioner
)
from ccai.provisioning.venues.crusoe.crusoeprojectconfig import (
    CrusoeProjectConfig
)

from ccai.interfaces.cloudacceleratorspec import CloudAcceleratorSpec
from ccai.provisioning.model.cloud.cloudinterconnect import (
    CloudInterconnect
)
from ccai.provisioning.venues.crusoe.crusoeerrors import (
    CrusoeValidationError
)
from ccai.tests.provisioning.venues.crusoe._mockclient import (
    MockCrusoeClient
)
from ccai.tests.provisioning.venues.crusoe._specfactory import basic_spec
from ccai.tests.provisioning.venues.crusoe.factories import _Aspects


def _venue() -> CloudVenue:
    rtnval = CloudVenue(name="crusoe-test", provider="crusoe",
                        region="us-east1", credential="crusoe-cred")
    return rtnval


def _config() -> CrusoeProjectConfig:
    rtnval = CrusoeProjectConfig(project_id="proj-1", location="us-east1-a")
    return rtnval


def _provisioner(*, client: Any, spec: Any = None,
                 vpn_control_plane: Any = None) -> CrusoeCloudProvisioner:
    rtnval = CrusoeCloudProvisioner(venue=_venue(), client=client,
                                    project_config=_config(), spec=spec,
                                    vpn_control_plane=vpn_control_plane)
    return rtnval


class _Response:
    def __init__(self, *, status: int, payload: Dict[str, Any]) -> None:
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers: Dict[str, str] = {}
        self.content = self.text.encode("utf-8")
        return

    def json(self) -> Dict[str, Any]:
        return self._payload


class _FakeCrusoeSession:
    """
        requests.Session stand-in: every list is empty, every create echoes
        the body with an id.
    """

    def __init__(self) -> None:
        self.verify = True
        self.headers: Dict[str, str] = {}
        self.calls: List[str] = []
        return

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        self.calls.append("{} {}".format(method, url))
        if method == "GET":
            return _Response(status=200, payload={"items": []})
        body = json.loads(kwargs.get("data") or b"{}")
        body["id"] = "id-{}".format(len(self.calls))
        return _Response(status=200, payload=body)


def _real_client() -> CrusoeClient:
    secret = base64.urlsafe_b64encode(b"0123456789abcdef").decode("ascii")
    credential = CrusoeApiKeyCredential(identifier="crusoe-cred",
                                        categories=["cloud-venue"],
                                        access_key_id="AK1", secret=secret)
    client = CrusoeClient(credential=credential)
    client._session = _FakeCrusoeSession()
    return client


class _ProtocolVpnControlPlane:
    def __init__(self) -> None:
        self.minted: List[str] = []
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        self.minted.append("tskey-auth-1")
        return "tskey-auth-1"

    def list_devices(self, *, aspects: Any) -> list:
        return []

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        return


def test_myt160_destroy_terminates_instances_before_deleting_disks():
    """
        MYT-160: destroy deletes attached disks (step 1) before terminating
        the instances (step 2).
    """
    client = MockCrusoeClient()
    order: List[str] = []
    disk_delete = client.disks.delete
    vm_terminate = client.vms.terminate

    def _delete(**kwargs: Any) -> None:
        order.append("disk")
        return disk_delete(**kwargs)

    def _terminate(**kwargs: Any) -> Any:
        order.append("vm")
        return vm_terminate(**kwargs)

    prov = _provisioner(client=client, spec=basic_spec())
    prov.apply(aspects=_Aspects(runid="run-1"))
    client.disks.delete = _delete
    client.vms.terminate = _terminate
    prov.destroy(aspects=_Aspects(runid="run-1", confirm=True))
    assert order.index("vm") < order.index("disk"), order
    return


def test_myt408_foreign_vm_with_same_name_is_not_terminated():
    """
        MYT-408: a project VM named like the spec instance but labelled for
        another run is terminated on instance-type drift.
    """
    client = MockCrusoeClient()
    other = _provisioner(client=client, spec=basic_spec(
        instance_size="c1.large"))
    other.apply(aspects=_Aspects(runid="other-run"))
    foreign_ids = [vm.vm_id for vm in client.vms.list(project_id="proj-1")]
    prov = _provisioner(client=client, spec=basic_spec())
    with testbase.raises(ProvisioningOwnershipError):
        prov.apply(aspects=_Aspects(runid="run-1", confirm=True))
    still = [vm.vm_id for vm in client.vms.list(project_id="proj-1")]
    assert all(vm_id in still for vm_id in foreign_ids), \
        "other run's VM terminated"
    return


def test_myt409_volume_reattached_after_instance_recreate():
    """
        MYT-409: after an UPDATE-by-recreate the existing disk is never
        attached to the new VM.
    """
    client = MockCrusoeClient()
    _provisioner(client=client, spec=basic_spec()).apply(
        aspects=_Aspects(runid="run-1"))
    _provisioner(client=client, spec=basic_spec(
        instance_size="c1.large")).apply(
        aspects=_Aspects(runid="run-1", confirm=True))
    new_vm = client.vms.list(project_id="proj-1")[0]
    disk = client.disks.list(project_id="proj-1")[0]
    assert disk.attached_to == new_vm.vm_id, \
        "disk attached to {!r}, new VM is {!r}".format(disk.attached_to,
                                                      new_vm.vm_id)
    return


def test_myt165_crusoe_inventory_covers_created_resources():
    """
        MYT-165 (Crusoe site): 'sg' and 'keypair' records are reported as
        created but never inventoried.
    """
    client = MockCrusoeClient()
    prov = _provisioner(client=client, spec=basic_spec())
    result = prov.apply(aspects=_Aspects(runid="run-1"))
    names = {r.name for r in prov.inventory(aspects=_Aspects(runid="run-1"))}
    # restclient-crusoe 1.3.0 cannot list security groups: the venue
    # declares its enumerable kinds and the engine VERIFY skips the rest.
    kinds = prov.inventory_kinds()
    missing = [r.name for r in result.created
               if r.kind in kinds and r.name not in names]
    assert missing == [], "created but not in inventory: {}".format(missing)
    assert "kp-a" in names
    return


def test_myt081_crusoe_authkey_minted_through_protocol():
    """
        MYT-081 (Crusoe site): mint_authkey is never called; the launch
        user-data carries no auth key.
    """
    client = MockCrusoeClient()
    vpn = _ProtocolVpnControlPlane()
    prov = _provisioner(client=client, spec=basic_spec(with_vpn=True),
                        vpn_control_plane=vpn)
    prov.apply(aspects=_Aspects(runid="run-1"))
    assert len(vpn.minted) == 1, "mint_authkey was never called"
    return


def test_newb1_destroy_with_published_crusoe_client():
    """
        NEW-B1: restclient-crusoe 1.3.0 placement-group methods raise
        NotImplementedError; destroy calls placement_groups.list
        unconditionally, so every destroy fails.
    """
    prov = _provisioner(client=_real_client(), spec=None)
    prov.destroy(aspects=_Aspects(runid="run-1", confirm=True))
    return


def test_newb1_inventory_with_published_crusoe_client():
    """
        NEW-B1: inventory calls placement_groups.list unconditionally.
    """
    prov = _provisioner(client=_real_client(), spec=None)
    prov.inventory(aspects=_Aspects(runid="run-1"))
    return


def test_newb1_apply_network_and_subnet_with_published_crusoe_client():
    """
        NEW-B1: restclient-crusoe 1.3.0 subnets.list/create need project_id
        (SemanticError otherwise); the venue passes only vpc_id.
    """
    spec = basic_spec()
    spec.security_groups.clear()
    spec.instances[0].security_groups = []
    # The fake session models no async operations (disk attach).
    spec.volumes.clear()
    prov = _provisioner(client=_real_client(), spec=spec)
    prov.apply(aspects=_Aspects(runid="run-1"))
    return


def test_myt408_destroy_spares_other_runs_ssh_key():
    """
        MYT-408: SSH keys carry no labels; each run registers its key under
        a run-scoped name and destroy deletes only its own.
    """
    client = MockCrusoeClient()
    _provisioner(client=client, spec=basic_spec()).apply(
        aspects=_Aspects(runid="other-run"))
    spec = basic_spec()
    spec.networks[0].name = "vpc-b"
    spec.subnets[0].network = "vpc-b"
    spec.security_groups[0].network = "vpc-b"
    spec.instances[0].name = "node-1"
    spec.volumes[0].name = "vol-1"
    spec.volumes[0].attached_to = "node-1"
    spec.subnets[0].name = "sub-b"
    spec.instances[0].subnet = "sub-b"
    prov = _provisioner(client=client, spec=spec)
    prov.apply(aspects=_Aspects(runid="run-1"))
    assert len(client.ssh_keys.list(project_id="proj-1")) == 2
    prov.destroy(aspects=_Aspects(runid="run-1", confirm=True))
    remaining = [k.name for k in client.ssh_keys.list(project_id="proj-1")]
    assert len(remaining) == 1
    assert remaining[0].startswith("kp-a-")
    assert remaining[0] == prov._key_name_for(name="kp-a",
                                              run_id="other-run")
    return


def test_myt418_crusoe_hostname_template_tokens():
    """
        MYT-418: the Crusoe renderer understands every documented token,
        not only '{name}'.
    """
    client = MockCrusoeClient()
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join.hostname_template = "gpu-{instance_name}-{index}"
    prov = _provisioner(client=client, spec=spec,
                        vpn_control_plane=_ProtocolVpnControlPlane())
    prov.apply(aspects=_Aspects(runid="run-1"))
    assert "gpu-node-0-0" in client.vms.launch_specs[0].user_data
    return


def test_newb1_validate_rejects_security_groups_and_ib():
    """
        NEW-B1 (D42 P4): with restclient-crusoe 1.3.0 (no security-group or
        placement-group API) a spec declaring a security group or an IB
        interconnect fails validate, naming the missing API.
    """
    accel = CloudAcceleratorSpec(kind="GPU", model="H100_SXM", count=8,
                                 interconnect="NVSWITCH", memory_gb=80)
    spec = basic_spec(accelerators=[accel], interconnect=CloudInterconnect(
        kind="INFINIBAND_NDR", bandwidth_gbps=400))
    prov = _provisioner(spec=spec, client=MockCrusoeClient())
    with testbase.raises(CrusoeValidationError) as caught:
        prov.validate(aspects=_Aspects(runid="run-1"))
    message = str(caught.exception)
    assert "sg-a" in message and "security-group API" in message
    assert "placement-group API" in message

    plain = _provisioner(spec=basic_spec(with_security_group=False),
                         client=MockCrusoeClient())
    assert plain.validate(aspects=_Aspects(runid="run-1")).ok is True
    return
