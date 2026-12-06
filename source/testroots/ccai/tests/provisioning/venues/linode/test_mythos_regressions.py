"""
    .. module:: test_mythos_regressions
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the verified Mythos findings on the
               linode venue (moved in from the verification repros).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import json

from typing import Any, Dict, List

from ccai import testbase

from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.credentials.linodeapitokencredential import (
    LinodeApiTokenCredential
)
from ccai.restclient.linode.linoderestclient import LinodeRestClient

from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import (
    ProvisioningAspects
)
from ccai.provisioning.model.cloud.clouddnsrecord import CloudDnsRecord
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.state.redactforpersistence import (
    redact_for_persistence
)
from ccai.provisioning.venues.linode.linodecloudprovisioner import (
    LinodeCloudProvisioner
)
from ccai.provisioning.venues.linode.linodereader import LinodeReader
from ccai.provisioning.venues.linode.linoderegionconfig import (
    LinodeRegionConfig
)
from ccai.provisioning.venues.linode.linodetagtranslator import (
    LinodeTagTranslator
)

from ccai.tests.provisioning.venues.linode._mocklinodeclient import (
    MockLinodeClient
)
from ccai.tests.provisioning.venues.linode._specfactory import basic_spec


def _aspects(runid: str = "testrun01", confirm: bool = False) -> ProvisioningAspects:
    rtnval = ProvisioningAspects(runid=runid, confirm=confirm,
                                 verify_timeout=30.0, verify_interval=0.05)
    return rtnval


def _provisioner(*, client: Any, spec: Any,
                 vpn_control_plane: Any = None,
                 venue_name: str = "linode-test") -> LinodeCloudProvisioner:
    rtnval = LinodeCloudProvisioner(
        venue=CloudVenue(name=venue_name, provider="linode",
                         region="us-east", credential="linode-test"),
        credential=LinodeApiTokenCredential(
            identifier="linode-test", categories=["cloud-venue"],
            token="linode-token-value"),
        region_config=LinodeRegionConfig(
            region="us-east", object_storage_cluster="us-east-1",
            default_tags={"ccai:component": "test"}),
        spec=spec, client=client, vpn_control_plane=vpn_control_plane)
    return rtnval


class _ProtocolVpn:
    """
        Implements only the IVPNControlPlane protocol.
    """

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        return "tskey-secret-123"

    def list_devices(self, *, aspects: Any) -> list:
        return []

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        return


class _Response:
    def __init__(self, *, payload: Dict[str, Any]) -> None:
        self.status_code = 200
        self.text = json.dumps(payload)
        self._payload = payload
        return

    def json(self) -> Dict[str, Any]:
        return self._payload


class _FakeSession:
    """
        requests.Session stand-in serving one domain with one record.
    """

    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        return

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        if url.endswith("/domains"):
            return _Response(payload={"data": [
                {"id": 7, "domain": "example.com", "type": "master"}],
                "page": 1, "pages": 1})
        if url.endswith("/domains/7/records"):
            return _Response(payload={"data": [
                {"id": 70, "name": "www", "type": "A",
                 "target": "203.0.113.1"}], "page": 1, "pages": 1})
        return _Response(payload={"data": [], "page": 1, "pages": 1})


def test_myt087_find_dns_record_with_real_client():
    """
        MYT-087: LinodeDomain.records is a method; iterating it raises
        TypeError whenever the zone exists.
    """
    client = LinodeRestClient(token="t", session=_FakeSession())
    reader = LinodeReader(client=client, run_id="r1",
                          translator=LinodeTagTranslator())
    record = reader.find_dns_record(zone="example.com", name="www")
    assert record is not None
    return


def test_myt164_destroy_reports_failed_deletes():
    """
        MYT-164: every delete failure is swallowed silently; destroy returns
        normally while the instance still exists.
    """
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=basic_spec())
    prov.apply(aspects=_aspects())
    for instance in client.linode.instances():
        def _refuse() -> None:
            raise RuntimeError("API refused delete")
        instance.delete = _refuse
    raised = False
    try:
        prov.destroy(aspects=_aspects(confirm=True))
    except Exception:
        raised = True
    assert raised is True, "destroy reported success with the instance left"
    return


def test_myt165_linode_inventory_covers_created_resources():
    """
        MYT-165: apply reports 'subnet' and 'keypair' (and bucket/dns) as
        created; inventory never lists them, so engine VERIFY fails.
    """
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=basic_spec())
    result = prov.apply(aspects=_aspects())
    names = {r.name for r in prov.inventory(aspects=_aspects())}
    missing = [r.name for r in result.created if r.name not in names]
    assert missing == [], "created but not in inventory: {}".format(missing)
    return


def test_myt278_user_data_not_persisted_in_attributes():
    """
        MYT-278: the base64 user-data (with the VPN auth key) is stored in
        attributes['metadata_user_data'] and survives redact_for_persistence.
    """
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=basic_spec(with_vpn=True),
                        vpn_control_plane=_ProtocolVpn())
    result = prov.apply(aspects=_aspects())
    instance = [r for r in result.created if r.kind == "instance"][0]
    redacted = redact_for_persistence(value={"attributes": dict(
        instance.attributes)})
    original = instance.attributes.get("metadata_user_data", None)
    persisted = redacted["attributes"].get("metadata_user_data", None)
    assert original is None or persisted != original, \
        "user-data blob persisted unredacted"
    return


def test_myt418_linode_hostname_template_name_token():
    """
        MYT-418 (Linode site): hostname_template '{name}' (the model's
        token) makes str.format(instance_name=...) raise KeyError.
    """
    spec = basic_spec(with_vpn=True)
    spec.instances[0].vpn_join = VPNJoinSpec(
        provider="tailscale", control_plane_credential="ts-cred",
        hostname_template="{name}", advertise_tags=["tag:ci"])
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=spec,
                        vpn_control_plane=_ProtocolVpn())
    prov.apply(aspects=_aspects())
    user_data = client.linode.instances()[0].metadata["user_data"]
    assert "inst-a" in base64.b64decode(user_data).decode("utf-8")
    return


def test_myt422_instance_attached_to_vpc_subnet():
    """
        MYT-422: instance_create is sent no 'interfaces', so the instance is
        never placed on the declared VPC subnet.
    """
    client = MockLinodeClient()
    sent: List[Dict[str, Any]] = []
    namespace = client.linode
    original = namespace.instance_create

    def _create(**kwargs: Any) -> Any:
        sent.append(dict(kwargs))
        kwargs.pop("interfaces", None)
        return original(**kwargs)

    namespace.instance_create = _create
    prov = _provisioner(client=client, spec=basic_spec())
    prov.apply(aspects=_aspects())
    interfaces = sent[0].get("interfaces", None)
    assert interfaces is not None and any(
        entry.get("purpose") == "vpc" for entry in interfaces), \
        "no VPC interface sent: {}".format(sorted(sent[0]))
    return


def test_myt423_all_dns_values_published():
    """
        MYT-423: only values[0] of a multi-value record is created.
    """
    spec = basic_spec()
    spec.dns_records[0] = CloudDnsRecord(
        zone="example.com", name="api", record_type="A",
        values=["10.0.0.1", "10.0.0.2"], ttl_seconds=300)
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=spec)
    prov.apply(aspects=_aspects())
    domain = client.domains()[0]
    targets = sorted(record.target for record in domain.records())
    assert targets == ["10.0.0.1", "10.0.0.2"], targets
    return


def test_myt596_labels_fit_linode_limits_with_uuid_runid():
    """
        MYT-596: with a UUID run id the volume / firewall labels exceed
        Linode's 32-character limit (Linode API reference: post-volume
        label maxLength 32; post-firewalls label 3..32).
    """
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=basic_spec())
    prov.apply(aspects=_aspects(runid="3f2c9a1e-6b7d-4c1a-9e2f-0a1b2c3d4e5f"))
    too_long = [v.label for v in client.volumes() if len(v.label) > 32]
    too_long += [f.label for f in client.networking.firewalls()
                 if len(f.label) > 32]
    assert too_long == [], too_long
    return


def test_myt597_destroy_spares_vpc_of_run_with_longer_id():
    """
        MYT-597: VPC ownership is a label-prefix match; destroying run 'ci'
        deletes the VPC of run 'ci-2'.
    """
    client = MockLinodeClient()
    _provisioner(client=client, spec=basic_spec()).apply(
        aspects=_aspects(runid="ci-2"))
    before = [v.label for v in client.vpcs()]
    _provisioner(client=client, spec=None).destroy(
        aspects=_aspects(runid="ci", confirm=True))
    after = [v.label for v in client.vpcs()]
    assert after == before, "run 'ci' destroyed {}".format(
        sorted(set(before) - set(after)))
    return


def test_myt596_legacy_labelled_vpc_is_still_this_runs():
    """
        D42 P1: a VPC created under the legacy label
        'codecraftai-<run_id>-<name>' is adopted by apply (not duplicated)
        and removed by destroy.
    """
    client = MockLinodeClient()
    spec = basic_spec()
    net = spec.networks[0]
    client.vpcs.create(label="codecraftai-testrun01-{}".format(net.name),
                       region=net.region)
    prov = _provisioner(client=client, spec=spec)
    prov.apply(aspects=_aspects())
    assert len(client.vpcs()) == 1
    prov.destroy(aspects=_aspects(confirm=True))
    assert client.vpcs() == []
    return


def test_myt164_destroy_sweeps_past_a_refused_delete():
    """
        MYT-164 / D42 P3: a refused instance delete does not stop the rest
        of the teardown; the VPC and firewall are still removed.
    """
    client = MockLinodeClient()
    prov = _provisioner(client=client, spec=basic_spec())
    prov.apply(aspects=_aspects())
    for instance in client.linode.instances():
        def _refuse() -> None:
            raise RuntimeError("API refused delete")
        instance.delete = _refuse
    with testbase.raises(ProvisioningDestroyError):
        prov.destroy(aspects=_aspects(confirm=True))
    assert client.vpcs() == []
    assert client.networking.firewalls() == []
    return
