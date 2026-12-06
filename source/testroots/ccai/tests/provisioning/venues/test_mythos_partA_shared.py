"""
    .. module:: test_mythos_partA_shared
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the shared venue helpers added by the
        Mythos part-A fixes (runscope, destroysweep, vpnauthkeys,
        venuevalidation).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


from typing import Any

from ccai.errors.exceptions import ConfigurationError
from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.model.cloud.preemptionpolicy import PreemptionPolicy
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.runscope import (
    RunResourceMatch, classify_run_resource, raise_foreign_resource_conflict,
    require_runid, run_scoped_name, run_scoped_token
)
from ccai.provisioning.venues.venuevalidation import (
    preemption_policy_errors, vpn_join_errors
)
from ccai.provisioning.venues.vpnauthkeys import mint_vpn_authkey

from ccai.tests.provisioning.venues._vpncontrolplanedouble import (
    RecordingVPNControlPlane
)


def test_require_runid() -> None:
    """
        D42 P6 / MYT-589: no run id, no venue call.
    """
    assert require_runid(aspects=ProvisioningAspects(runid="r1"),
                         venue_name="v") == "r1"
    assert require_runid(aspects={"runid": "r2"}, venue_name="v") == "r2"
    with testbase.raises(SchemaSemanticError):
        require_runid(aspects=ProvisioningAspects(), venue_name="v")
    return


def test_run_scoped_names_keep_the_whole_token() -> None:
    """
        D42 P1: the run token is never truncated away.
    """
    token = run_scoped_token(run_id="run-1")
    assert len(token) == 8 and token != run_scoped_token(run_id="run-2")
    name = run_scoped_name(base="a" * 80, run_id="run-1", max_length=24)
    assert len(name) == 24 and name.endswith("-" + token)
    return


def test_classify_run_resource() -> None:
    """
        D42 P1 / P2: legacy names are matched by marker; a current name
        with another run's marker is foreign.
    """
    common = {"current_name": "cur", "run_markers": {"r1"},
              "legacy_names": ["old"]}
    assert classify_run_resource(name="cur", marker="r1", **common) == \
        RunResourceMatch.CURRENT
    assert classify_run_resource(name="cur", marker="r9", **common) == \
        RunResourceMatch.FOREIGN
    assert classify_run_resource(name="old", marker="r1", **common) == \
        RunResourceMatch.LEGACY
    assert classify_run_resource(name="old", marker="r9", **common) == \
        RunResourceMatch.NONE
    with testbase.raises(ProvisioningOwnershipError):
        raise_foreign_resource_conflict(kind="bucket", name="cur",
                                        marker="r9", run_id="r1",
                                        venue_name="v")
    return


def test_destroy_sweep_runs_every_step_then_raises() -> None:
    """
        D42 P3: failures are collected, later steps still run.
    """
    sweep = DestroySweep(venue_name="v")
    ran = []

    def _fail() -> None:
        raise RuntimeError("boom")

    assert sweep.attempt(step="a", func=_fail) is False
    assert sweep.attempt(step="b", func=lambda: ran.append("b")) is True
    with testbase.raises(ProvisioningDestroyError) as caught:
        sweep.raise_if_failed()
    assert ran == ["b"]
    assert [step for step, _ in caught.exception.failures] == ["a"]
    return


def test_destroy_sweep_never_swallows_configuration_errors() -> None:
    """
        A ConfigurationError ends the run; it is not collected.
    """
    sweep = DestroySweep(venue_name="v")

    def _bad() -> None:
        raise ConfigurationError("bad config")

    with testbase.raises(ConfigurationError):
        sweep.run(step="a", func=_bad)
    return


class _Instance:
    """
        Minimal instance for the validation and mint helpers.
    """

    def __init__(self, *, vpn_join: Any = None,
                 preemption_policy: Any = PreemptionPolicy.FAIL) -> None:
        self.name = "web"
        self.vpn_join = vpn_join
        self.preemption_policy = preemption_policy
        return


def test_mint_vpn_authkey() -> None:
    """
        MYT-076: one single-use key per instance; no join, no key; no
        control plane, ConfigurationError.
    """
    join = VPNJoinSpec(provider="tailscale", control_plane_credential="c",
                       hostname_template="{name}")
    plane = RecordingVPNControlPlane()
    key = mint_vpn_authkey(instance=_Instance(vpn_join=join),
                           vpn_control_plane=plane, aspects=None)
    assert key == "tskey-test-1"
    assert plane.mint_calls[0]["reusable"] is False
    assert mint_vpn_authkey(instance=_Instance(), vpn_control_plane=plane,
                            aspects=None) is None
    with testbase.raises(ConfigurationError):
        mint_vpn_authkey(instance=_Instance(vpn_join=join),
                         vpn_control_plane=None, aspects=None)
    return


def test_venue_validation_rejects_reacquire_and_twingate() -> None:
    """
        MYT-398 / D42: REACQUIRE without a reacquire hook, and Twingate
        joins, are validate errors.
    """
    instances = [_Instance(preemption_policy=PreemptionPolicy.REACQUIRE)]
    errors = preemption_policy_errors(provisioner=object(),
                                      instances=instances, venue_name="v")
    assert len(errors) == 1 and "REACQUIRE" in errors[0]["error"]

    join = VPNJoinSpec(provider="twingate", control_plane_credential="c",
                       hostname_template="{name}", connector_only=True)
    errors = vpn_join_errors(instances=[_Instance(vpn_join=join)],
                             venue_name="v")
    assert len(errors) == 1 and "Twingate" in errors[0]["error"]
    return
