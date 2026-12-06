"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               equinix_metal venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, List

from ccai import testbase
from ccai.interfaces.ivpncontrolplane import VPNDeviceRecord
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)

from ccai.credentials.equinixmetalapitokencredential import (
    EquinixMetalApiTokenCredential
)
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.equinix_metal.equinixmetalcloudprovisioner import (
    EquinixMetalCloudProvisioner
)
from ccai.provisioning.venues.equinix_metal.metalprojectconfig import (
    MetalProjectConfig
)

from ccai.tests.provisioning.venues.equinix_metal._mockmetalclient import (
    MockMetalClient
)
from ccai.tests.provisioning.venues.equinix_metal._specfactory import (
    basic_spec
)


class _ProtocolVpnControlPlane:
    def __init__(self) -> None:
        self.minted: List[str] = []
        self.devices: List[Any] = []
        self.deleted: List[str] = []
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        self.minted.append("tskey-auth-1")
        return "tskey-auth-1"

    def list_devices(self, *, aspects: Any) -> list:
        return list(self.devices)

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        self.deleted.append(device_id)
        return


def _provisioner(*, client: Any, spec: Any,
                 vpn_control_plane: Any = None) -> EquinixMetalCloudProvisioner:
    rtnval = EquinixMetalCloudProvisioner(
        venue=CloudVenue(name="metal-test", provider="equinix-metal",
                         account="proj-test", region="sv",
                         credential="equinix-test"),
        credential=EquinixMetalApiTokenCredential(
            identifier="equinix-test", categories=["cloud-venue"],
            token="metal-test-token"),
        project_config=MetalProjectConfig(
            project_id="proj-test", metro="sv",
            default_tags={"ccai:component": "test"}),
        spec=spec, client=client, vpn_control_plane=vpn_control_plane)
    return rtnval


def _aspects() -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid="testrun01", verify_timeout=5.0,
                                 verify_interval=0.01)
    return rtnval


def test_myt081_metal_authkey_minted_through_protocol():
    """
        MYT-081 (Equinix Metal site): mint_authkey is never called; the
        device userdata carries no auth key.
    """
    vpn = _ProtocolVpnControlPlane()
    prov = _provisioner(client=MockMetalClient(project_id="proj-test"),
                        spec=basic_spec(with_vpn=True),
                        vpn_control_plane=vpn)
    prov.apply(aspects=_aspects())
    assert len(vpn.minted) == 1, "mint_authkey was never called"
    return


def test_myt418_hostname_rendered_and_deregistered_from_fresh_process():
    """
        MYT-418/595: the join hostname is rendered from the template
        ('metal-{instance_name}' -> 'metal-dev-a') into the userdata, and a
        destroy from a fresh provisioner de-registers that device.
    """
    client = MockMetalClient(project_id="proj-test")
    vpn = _ProtocolVpnControlPlane()
    spec = basic_spec(with_vpn=True)
    _provisioner(client=client, spec=spec,
                 vpn_control_plane=vpn).apply(aspects=_aspects())
    userdata = client.list_devices()[0].get("userdata", "")
    assert "metal-dev-a" in userdata
    assert "{instance_name}" not in userdata
    vpn.devices = [VPNDeviceRecord(device_id="ts-1", hostname="metal-dev-a",
                                   overlay_address=None),
                   VPNDeviceRecord(device_id="ts-2", hostname="other",
                                   overlay_address=None)]
    _provisioner(client=client, spec=spec, vpn_control_plane=vpn).destroy(
        aspects=ProvisioningAspects(runid="testrun01", confirm=True,
                                    verify_timeout=5.0,
                                    verify_interval=0.01))
    assert vpn.deleted == ["ts-1"]
    return


class _FailingDeleteClient(MockMetalClient):
    """
        MockMetalClient whose device delete fails (API error).
    """

    def delete_device(self, *, device_id: str) -> None:
        raise RuntimeError("device locked")


def test_destroy_sweeps_everything_then_raises():
    """
        D42 P3: a failed device delete no longer vanishes silently: the rest
        of the run is still torn down and destroy then raises.
    """
    client = _FailingDeleteClient(project_id="proj-test")
    spec = basic_spec()
    _provisioner(client=client, spec=spec).apply(aspects=_aspects())
    with testbase.raises(ProvisioningDestroyError):
        _provisioner(client=client, spec=spec).destroy(
            aspects=ProvisioningAspects(runid="testrun01", confirm=True,
                                        verify_timeout=5.0,
                                        verify_interval=0.01))
    assert client.list_vlans() == []
    assert client.list_ssh_keys() == []
    return
