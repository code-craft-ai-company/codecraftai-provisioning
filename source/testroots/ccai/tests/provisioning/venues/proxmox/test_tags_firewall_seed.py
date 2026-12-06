"""
    .. module:: test_tags_firewall_seed
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for Proxmox legal ownership tags and clone
               rollback (MYT-169), VM firewall enablement (MYT-280),
               pre-provisioned bridges (MYT-601) and the NoCloud seed ISO
               cloud-init route (NEW-C3).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re

from ccai import testbase

from ccai.provisioning.model.cloud.cloudegressrule import CloudEgressRule
from ccai.provisioning.model.cloud.cloudingressrule import CloudIngressRule
from ccai.provisioning.model.cloud.cloudsecuritygroup import (
    CloudSecurityGroup
)
from ccai.provisioning.venues.proxmox.proxmoxcloudprovisioner import (
    ProxmoxCloudProvisioner
)
from ccai.provisioning.venues.proxmox.pveerrors import PveValidationError
from ccai.provisioning.venues.proxmox.pvenaming import (
    LEGACY_OWNER_TAG, OWNER_TAG, cidata_iso_name, legacy_run_id_tag,
    legacy_vm_name_for, run_id_tag, vm_name_for
)
from ccai.provisioning.venues.proxmox.pvetagtranslator import (
    PveTagTranslator
)
from ccai.restclient.proxmox.model.proxmoxvmstatus import ProxmoxVmStatus

from ccai.tests.provisioning.venues.proxmox._mockclient import (
    MockProxmoxClient
)
from ccai.tests.provisioning.venues.proxmox._specfactory import (
    basic_spec, make_credential, make_resolver
)


# Proxmox VE pve-common JSONSchema.pm: $PVE_TAG_RE
_PVE_TAG_RE = re.compile(r"^[a-z0-9_][a-z0-9_\-\+\.]*\Z", re.IGNORECASE)

_RUN_ID = "testrun01"


def _provisioner(*, venue, client, spec, output_root=".output"):
    """
        Build a ProxmoxCloudProvisioner over a mock client.
    """
    rtnval = ProxmoxCloudProvisioner(venue=venue, credential=make_credential(),
                                     client=client, spec=spec,
                                     resolver=make_resolver(),
                                     output_root=output_root)
    return rtnval


def _spec_with_group(*, ingress, egress=None):
    """
        basic_spec() whose VM carries one security group.
    """
    spec = basic_spec()
    spec.security_groups.append(CloudSecurityGroup(
        name="web", network=spec.networks[0].name, ingress_rules=ingress,
        egress_rules=egress if egress is not None else []))
    spec.instances[0].security_groups = ["web"]
    rtnval = spec
    return rtnval


# ---------------------------------------------------------------- MYT-169

def test_written_tags_are_legal_pve_tags(venue, aspects, tmp_path) -> None:
    """
        MYT-169: every tag the venue writes passes pve-tag validation.
    """
    tags = [OWNER_TAG, run_id_tag(run_id=_RUN_ID),
            run_id_tag(run_id="Run_A/1")]
    tags.extend(PveTagTranslator.to_pve(neutral_tags={
        "env": "dev", "Team Name": "Ops/QA", "-x": "a=b"}))
    bad = [t for t in tags if _PVE_TAG_RE.match(t) is None]
    assert bad == [], bad

    client = MockProxmoxClient()
    _provisioner(venue=venue, client=client,
                 spec=basic_spec(tags={"team": "ml"}),
                 output_root=str(tmp_path)).apply(aspects=aspects)
    written = client.all_vms()[0].tags
    assert [t for t in written if _PVE_TAG_RE.match(t) is None] == []
    return


def test_run_tags_of_similar_run_ids_differ() -> None:
    """
        MYT-169: run ids that sanitise alike keep distinct run tags.
    """
    assert run_id_tag(run_id="Run_A") != run_id_tag(run_id="run-a")
    return


def test_legacy_tagged_vm_is_still_the_runs(venue, confirm_aspects,
                                            tmp_path) -> None:
    """
        MYT-169 (D42 P1): a VM carrying the old ``codecraftai-run-id=``
        tag under the legacy name is matched: destroy removes it.
    """
    client = MockProxmoxClient()
    client.vms_state[9100] = {"node": "pve-node-1", "status": ProxmoxVmStatus(
        vmid=9100, name=legacy_vm_name_for(spec_name="node", run_id=_RUN_ID),
        status="running", template=False, cpus=2, maxmem=1,
        tags=[LEGACY_OWNER_TAG, legacy_run_id_tag(run_id=_RUN_ID)])}
    _provisioner(venue=venue, client=client, spec=None,
                 output_root=str(tmp_path)).destroy(aspects=confirm_aspects)
    assert client.vms_state == {}
    return


def test_failed_tagging_deletes_the_clone(venue, aspects, tmp_path) -> None:
    """
        MYT-169: when configuring the clone fails (Proxmox refusing the
        tags), the clone is deleted, not orphaned untagged.
    """
    client = MockProxmoxClient()

    def refusing_set_tags(**kwargs):
        raise RuntimeError("invalid characters in tag")

    client.qemu.set_tags = refusing_set_tags
    with testbase.raises(RuntimeError):
        _provisioner(venue=venue, client=client, spec=basic_spec(),
                     output_root=str(tmp_path)).apply(aspects=aspects)
    assert client.clone_vm_calls == 1
    assert client.vms_state == {}
    return


# ---------------------------------------------------------------- MYT-280

def test_security_group_enables_the_vm_firewall(venue, aspects,
                                                tmp_path) -> None:
    """
        MYT-280: attaching a group switches the VM firewall on (options
        enable=1, policy_in=DROP) and sets firewall=1 on net0.
    """
    spec = _spec_with_group(ingress=[CloudIngressRule(
        protocol="tcp", from_port=22, to_port=22,
        source_cidrs=["10.0.0.0/8"])])
    client = MockProxmoxClient()
    _provisioner(venue=venue, client=client, spec=spec,
                 output_root=str(tmp_path)).apply(aspects=aspects)

    vmid = list(client.vms_state)[0]
    assert client.firewall_options[vmid] == {
        "enable": 1, "policy_in": "DROP", "policy_out": "ACCEPT"}
    net0 = client.vm_config[vmid]["net0"]
    assert "firewall=1" in net0.split(",")
    assert "bridge=vmbr-test" in net0.split(",")
    rule = client.firewall_rules[vmid][0]
    assert (rule.proto, rule.dport, rule.source) == ("tcp", "22",
                                                     "10.0.0.0/8")
    return


def test_icmp_has_no_port_and_egress_is_honoured(venue, aspects,
                                                 tmp_path) -> None:
    """
        MYT-280: ICMP carries no dport; declared egress becomes ``out``
        rules with an outbound DROP policy.
    """
    spec = _spec_with_group(
        ingress=[CloudIngressRule(protocol="icmp", from_port=0, to_port=0,
                                  source_cidrs=["10.0.0.0/8"])],
        egress=[CloudEgressRule(protocol="tcp", from_port=443, to_port=443,
                                dest_cidrs=["192.0.2.0/24"])])
    client = MockProxmoxClient()
    _provisioner(venue=venue, client=client, spec=spec,
                 output_root=str(tmp_path)).apply(aspects=aspects)

    vmid = list(client.vms_state)[0]
    rules = client.firewall_rules[vmid]
    inbound = [r for r in rules if r.rule_type == "in"]
    outbound = [r for r in rules if r.rule_type == "out"]
    assert (inbound[0].proto, inbound[0].dport) == ("icmp", None)
    assert (outbound[0].proto, outbound[0].dport, outbound[0].dest) == \
        ("tcp", "443", "192.0.2.0/24")
    assert client.firewall_options[vmid]["policy_out"] == "DROP"
    return


def test_validate_rejects_a_peer_group_rule(venue, aspects) -> None:
    """
        MYT-280: a source_sg rule cannot be a CIDR rule; validate refuses
        it instead of opening the port to everyone.
    """
    spec = _spec_with_group(ingress=[CloudIngressRule(
        protocol="tcp", from_port=5432, to_port=5432, source_sg="app")])
    with testbase.raises(PveValidationError) as caught:
        _provisioner(venue=venue, client=MockProxmoxClient(),
                     spec=spec).validate(aspects=aspects)
    assert "source_sg" in str(caught.exception)
    return


# ---------------------------------------------------------------- MYT-601

def test_missing_bridge_fails_before_anything_is_created(venue,
                                                         aspects) -> None:
    """
        MYT-601 (D42): bridges are pre-provisioned; a missing one fails
        plan / apply before any VM is cloned, and no bridge is created.
    """
    client = MockProxmoxClient(bridges=[])
    provisioner = _provisioner(venue=venue, client=client, spec=basic_spec())
    with testbase.raises(PveValidationError) as caught:
        provisioner.apply(aspects=aspects)
    assert "vmbr-test" in str(caught.exception)
    assert client.clone_vm_calls == 0
    assert client.create_bridge_calls == 0
    return


def test_bridge_is_reported_skipped_and_kept(venue, aspects, confirm_aspects,
                                             tmp_path) -> None:
    """
        MYT-601: apply reports the bridge as skipped (nothing claims it was
        created) and destroy leaves it in place.
    """
    client = MockProxmoxClient()
    provisioner = _provisioner(venue=venue, client=client, spec=basic_spec(),
                               output_root=str(tmp_path))
    result = provisioner.apply(aspects=aspects)
    assert [r for r in result.created if r.kind == "network"] == []
    assert "vmbr-test" in result.skipped

    provisioner.destroy(aspects=confirm_aspects)
    assert "vmbr-test" in client.bridges_state["pve-node-1"]
    return


# ---------------------------------------------------------------- NEW-C3

def test_cloud_init_does_not_use_the_snippet_route(venue, aspects,
                                                   tmp_path) -> None:
    """
        NEW-C3: upload_snippet / set_cloud_init_user_data always raise in
        restclient-proxmox 1.3.0; an instance with a keypair provisions
        through the NoCloud seed ISO instead.
    """
    client = MockProxmoxClient()

    def not_supported(**kwargs):
        raise NotImplementedError("not supported (restclient-proxmox 1.3.0)")

    client.storage.upload_snippet = not_supported
    client.qemu.set_cloud_init_user_data = not_supported
    _provisioner(venue=venue, client=client, spec=basic_spec(),
                 output_root=str(tmp_path)).apply(aspects=aspects)

    name = cidata_iso_name(vm_name=vm_name_for(spec_name="node",
                                               run_id=_RUN_ID))
    iso_image = client.iso_state["local"][name]
    assert b"ssh_authorized_keys" in iso_image
    assert client.all_vms()[0].status == "running"
    return


def test_failed_iso_upload_leaves_nothing_behind(venue, aspects,
                                                 tmp_path) -> None:
    """
        NEW-C3: when the seed ISO upload fails the clone is deleted.
    """
    client = MockProxmoxClient()
    client.fail_raw = "/upload"
    with testbase.raises(Exception):
        _provisioner(venue=venue, client=client, spec=basic_spec(),
                     output_root=str(tmp_path)).apply(aspects=aspects)
    assert client.clone_vm_calls == 1
    assert client.vms_state == {}
    return


def test_rendering_happens_before_the_clone(venue, aspects, tmp_path) -> None:
    """
        NEW-C3: a cloud-init rendering failure leaves no clone behind.
    """
    client = MockProxmoxClient()
    provisioner = _provisioner(venue=venue, client=client, spec=basic_spec(),
                               output_root=str(tmp_path))

    def failing_render(**kwargs):
        raise RuntimeError("render failed")

    provisioner._apply_stages._cloud_init_renderer.render_seed = \
        failing_render
    with testbase.raises(RuntimeError):
        provisioner.apply(aspects=aspects)
    assert client.clone_vm_calls == 0
    return


def test_destroy_deletes_the_seed_iso(venue, aspects, confirm_aspects,
                                      tmp_path) -> None:
    """
        NEW-C3: destroy removes the VM's seed ISO with the VM.
    """
    client = MockProxmoxClient()
    provisioner = _provisioner(venue=venue, client=client, spec=basic_spec(),
                               output_root=str(tmp_path))
    provisioner.apply(aspects=aspects)
    assert len(client.iso_state["local"]) == 1

    provisioner.destroy(aspects=confirm_aspects)
    assert client.iso_state["local"] == {}
    assert client.vms_state == {}
    return


# ---------------------------------------------------------------- MYT-076

def test_vpn_join_without_control_plane_creates_nothing(venue,
                                                        aspects) -> None:
    """
        MYT-076 (engine helper): a vpn_join needs a minted auth key; with no
        control plane apply raises ConfigurationError before any clone.
    """
    from ccai.errors.exceptions import ConfigurationError

    client = MockProxmoxClient()
    with testbase.raises(ConfigurationError):
        _provisioner(venue=venue, client=client,
                     spec=basic_spec(with_vpn=True)).apply(aspects=aspects)
    assert client.clone_vm_calls == 0
    return


def test_renderer_rejects_an_empty_auth_key() -> None:
    """
        MYT-076: the Tailscale cloud-init renderer refuses an empty-string
        auth key as well as None.
    """
    from ccai.interfaces.vpnjoinspec import VPNJoinSpec
    from ccai.provisioning.cloudinit.cloudinitrenderererror import (
        CloudInitRendererError
    )
    from ccai.provisioning.cloudinit.vpncloudinitrenderer import (
        render_cloud_init
    )

    spec = VPNJoinSpec(provider="tailscale",
                       control_plane_credential="ts-cred",
                       hostname_template="{name}")
    for authkey in (None, ""):
        with testbase.raises(CloudInitRendererError):
            render_cloud_init(spec=spec, authkey=authkey,
                              rendered_hostname="node-1",
                              image_family="ubuntu")
    return
