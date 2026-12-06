"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               hetzner venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai import testbase

from ccai.interfaces.ivpncontrolplane import VPNDeviceRecord
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.hetzner.hetznererrors import (
    HetznerValidationError
)
from ccai.credentials.hetznerapitokencredential import (
    HetznerApiTokenCredential
)
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.venues.hetzner.hetznerapplystages import (
    HetznerApplyStages
)
from ccai.provisioning.venues.hetzner.hetznercloudprovisioner import (
    HetznerCloudProvisioner
)
from ccai.provisioning.venues.hetzner.hetznerlocationconfig import (
    HetznerLocationConfig
)

from ccai.tests.provisioning.venues.hetzner._mockclient import (
    MockHetznerClient
)
from ccai.tests.provisioning.venues.hetzner._specfactory import basic_spec


def _aspects(confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid="testrun01", confirm=confirm,
                                 verify_timeout=30.0, verify_interval=0.05)
    return rtnval


def _provisioner(*, client: Any, spec: Any,
                 vpn_control_plane: Any = None) -> HetznerCloudProvisioner:
    rtnval = HetznerCloudProvisioner(
        venue=CloudVenue(name="hetzner-test", provider="hetzner",
                         region="nbg1", credential="hetzner-test"),
        credential=HetznerApiTokenCredential(
            identifier="hetzner-test", categories=["cloud-venue"],
            token="test-token-value"),
        location_config=HetznerLocationConfig(
            location="nbg1", default_labels={"ccai.component": "test"}),
        spec=spec, client=client, dns_client=None,
        vpn_control_plane=vpn_control_plane)
    return rtnval


class _SubnetRecordingClient(MockHetznerClient):
    """
        MockHetznerClient whose networks collection records add_subnet
        (the restclient's NetworkGroup.add_subnet).
    """

    def __init__(self) -> None:
        super().__init__()
        self.subnets_added: List[Dict[str, Any]] = []
        owner = self

        def _add_subnet(**kwargs: Any) -> None:
            owner.subnets_added.append(kwargs)
            return

        self.networks.add_subnet = _add_subnet
        return


class _AsyncDetachClient(MockHetznerClient):
    """
        Models the Hetzner API: detach is an asynchronous action (the volume
        stays attached when the call returns) and deleting an attached
        volume is refused.
    """

    def __init__(self) -> None:
        super().__init__()
        volumes = self.volumes
        original_delete = volumes.delete

        def _detach(*, volume: Any) -> None:
            self.detach_calls += 1      # action accepted, still attached
            return

        def _delete(**kwargs: Any) -> None:
            target = list(kwargs.values())[-1]
            if getattr(target, "server", None) is not None:
                raise RuntimeError("volume is attached (locked)")
            original_delete(**kwargs)
            return

        volumes.detach = _detach
        volumes.delete = _delete
        return


class _ProtocolVpnControlPlane:
    """
        Implements only the IVPNControlPlane protocol (no minted_authkey).
    """

    def __init__(self) -> None:
        self.minted: List[str] = []
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        key = "tskey-auth-{:04d}".format(len(self.minted) + 1)
        self.minted.append(key)
        return key

    def list_devices(self, *, aspects: Any) -> list:
        return []

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        return


def test_myt081_hetzner_authkey_minted_not_placeholder():
    """
        MYT-081: Hetzner reads a 'minted_authkey' attribute and falls back to
        'placeholder-authkey'; the real protocol's mint_authkey is never
        called.
    """
    client = MockHetznerClient()
    vpn = _ProtocolVpnControlPlane()
    prov = _provisioner(client=client,
                        spec=basic_spec(with_vpn=True, with_volume=False),
                        vpn_control_plane=vpn)
    prov.apply(aspects=_aspects())
    server = client.servers.get_by_name(name="srv-a")
    assert "placeholder-authkey" not in str(server.user_data)
    assert len(vpn.minted) == 1, "mint_authkey was never called"
    return


def test_myt162_subnets_are_created():
    """
        MYT-162: the spec's subnet 'sub-a' (10.0.1.0/24 in net-a) is never
        added to the network, so the server cannot attach to it.
    """
    client = _SubnetRecordingClient()
    prov = _provisioner(client=client, spec=basic_spec(with_volume=False))
    prov.apply(aspects=_aspects())
    ranges = [entry.get("ip_range") for entry in client.subnets_added]
    assert "10.0.1.0/24" in ranges, "no add_subnet call: {}".format(ranges)
    return


def test_myt163_volume_create_sends_location_or_server():
    """
        MYT-163: POST /volumes needs location or server (see the restclient's
        VolumeGroup.create docstring); the venue sends neither.
    """
    client = MockHetznerClient()
    sent: List[Dict[str, Any]] = []
    original = client.volumes.create

    def _create(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return original(**kwargs)

    client.volumes.create = _create
    prov = _provisioner(client=client, spec=basic_spec(with_volume=True))
    prov.apply(aspects=_aspects())
    assert len(sent) == 1
    assert sent[0].get("location") is not None \
        or sent[0].get("server") is not None, \
        "volume create body lacks location/server: {}".format(sorted(sent[0]))
    return


def test_myt592_icmp_rule_has_no_port():
    """
        MYT-592: an ICMP rule is sent with a 'port', which Hetzner accepts
        only for tcp/udp.
    """
    sg = CloudSecurityGroup(
        name="fw", network="net-a",
        ingress_rules=[CloudIngressRule(protocol="icmp", from_port=0,
                                        to_port=0,
                                        source_cidrs=["0.0.0.0/0"])])
    rules = HetznerApplyStages._firewall_rules_for(sg=sg)
    assert "port" not in rules[0], rules
    return


def test_myt592_egress_rules_are_sent():
    """
        MYT-592: declared egress rules are silently dropped.
    """
    sg = CloudSecurityGroup(
        name="fw", network="net-a",
        ingress_rules=[CloudIngressRule(protocol="tcp", from_port=22,
                                        to_port=22,
                                        source_cidrs=["0.0.0.0/0"])],
        egress_rules=[CloudEgressRule(protocol="tcp", from_port=443,
                                      to_port=443,
                                      dest_cidrs=["0.0.0.0/0"])])
    rules = HetznerApplyStages._firewall_rules_for(sg=sg)
    directions = [rule["direction"] for rule in rules]
    assert "out" in directions, rules
    return


def test_myt593_destroy_deletes_servers_despite_attached_volume():
    """
        MYT-593: destroy detaches (async) then immediately deletes the
        volume; the refusal aborts destroy before any server is deleted.
    """
    client = _AsyncDetachClient()
    prov = _provisioner(client=client, spec=basic_spec(with_volume=True))
    prov.apply(aspects=_aspects())
    try:
        prov.destroy(aspects=_aspects(confirm=True))
    except Exception:
        pass
    assert client.servers.get_by_name(name="srv-a") is None, \
        "server left running after destroy"
    return


class _DeviceListingVpnControlPlane(_ProtocolVpnControlPlane):
    """
        Protocol control plane that lists one registered device.
    """

    def __init__(self, *, hostname: str) -> None:
        super().__init__()
        self.deleted: List[str] = []
        self._hostname = hostname
        return

    def list_devices(self, *, aspects: Any) -> list:
        return [VPNDeviceRecord(device_id="dev-1", hostname=self._hostname,
                                overlay_address=None)]

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        self.deleted.append(device_id)
        return


def test_myt418_hetzner_join_hostname_rendered_from_template():
    """
        MYT-418: the join hostname comes from vpn_join.hostname_template
        ('{name}.example'), not the bare instance name.
    """
    client = MockHetznerClient()
    prov = _provisioner(client=client,
                        spec=basic_spec(with_vpn=True, with_volume=False),
                        vpn_control_plane=_ProtocolVpnControlPlane())
    prov.apply(aspects=_aspects())
    server = client.servers.get_by_name(name="srv-a")
    assert "srv-a.example" in str(server.user_data)
    return


def test_myt595_destroy_in_new_process_deregisters_by_hostname():
    """
        MYT-595: a destroy from a fresh provisioner (no in-memory device
        ids) de-registers the device matched by its rendered hostname.
    """
    client = MockHetznerClient()
    spec = basic_spec(with_vpn=True, with_volume=False)
    _provisioner(client=client, spec=spec,
                 vpn_control_plane=_ProtocolVpnControlPlane()).apply(
        aspects=_aspects())
    vpn = _DeviceListingVpnControlPlane(hostname="srv-a.example")
    fresh = _provisioner(client=client, spec=spec, vpn_control_plane=vpn)
    fresh.destroy(aspects=_aspects(confirm=True))
    assert vpn.deleted == ["dev-1"]
    return


def test_myt592_icmpv6_rule_is_rejected():
    """
        MYT-592: a protocol Hetzner firewalls cannot carry is refused rather
        than sent verbatim.
    """
    sg = CloudSecurityGroup(
        name="fw", network="net-a",
        ingress_rules=[CloudIngressRule(protocol="icmpv6", from_port=0,
                                        to_port=0,
                                        source_cidrs=["::/0"])])
    with testbase.raises(HetznerValidationError):
        HetznerApplyStages._firewall_rules_for(sg=sg)
    return


def test_myt593_destroy_raises_after_sweeping_when_a_delete_fails():
    """
        MYT-593 / D42 P3: a refused delete is reported after every other
        resource was attempted (servers, firewalls, networks are gone).
    """
    client = _AsyncDetachClient()
    prov = _provisioner(client=client, spec=basic_spec(with_volume=True))
    prov.apply(aspects=_aspects())
    with testbase.raises(ProvisioningDestroyError):
        prov.destroy(aspects=_aspects(confirm=True))
    assert client.servers.get_by_name(name="srv-a") is None
    assert client.firewalls.get_by_name(name="fw-a") is None
    assert client.networks.get_by_name(name="net-a") is None
    return
