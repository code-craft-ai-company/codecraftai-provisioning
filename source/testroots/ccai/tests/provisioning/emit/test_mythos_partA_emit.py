"""
    .. module:: test_mythos_partA_emit
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A landscape emitter fixes
        (MYT-072, MYT-765, MYT-766).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase  # noqa: F401  (testbase collects this module)


from typing import Any, Dict, List, Optional

from ccai.interfaces.ivpncontrolplane import VPNDeviceRecord
from ccai.provisioning.landscape.landscapeemitter import LandscapeEmitter
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)


class _Plane:
    """
        Control plane returning one device record (attribute access only).
    """

    def list_devices(self, *, aspects: Any) -> List[VPNDeviceRecord]:
        rtnval = [VPNDeviceRecord(device_id="d1", hostname="aws-inst-a",
                                  overlay_address="100.64.0.1")]
        return rtnval


def _emit(control_planes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    spec = {"apod": {"name": "lab"},
            "instances": [{"name": "inst-a",
                           "vpn_join": {"provider": "tailscale",
                                        "hostname_template":
                                            "aws-{instance_name}"}}]}
    inventory = {"aws": [ProvisionedResource(
        kind="instance", name="inst-a", venue_id="i-1",
        attributes={"private_ip": "10.0.0.5"},
        tags={"ccai:owner": "run1", "team": "x"})]}
    emitter = LandscapeEmitter(spec=spec, inventory=inventory,
                               control_planes=control_planes)
    rtnval = emitter.emit(aspects=None)
    return rtnval


def test_vpn_device_record_resolves_the_overlay_address() -> None:
    """
        MYT-072: the device record is read by attribute and matched on the
        rendered join hostname.
    """
    landscape = _emit(control_planes={"tailscale": _Plane()})
    overlay = landscape["apod"]["devices"][0]["addresses"].get("overlay")
    assert "100.64.0.1" in str(overlay)
    return


def test_tag_values_are_kept() -> None:
    """
        MYT-765: tags are emitted as a key/value mapping.
    """
    tags = _emit()["apod"]["devices"][0]["tags"]
    assert tags["team"] == "x"
    return
