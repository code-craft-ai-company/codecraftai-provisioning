"""
    .. module:: test_mythos_partA_engine
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A engine fixes (D42 P3,
        P6, MYT-074, MYT-075, MYT-399, MYT-400, MYT-589, MYT-766, MYT-010).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


import tempfile

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ccai.provisioning.aspects.provisioningaspects import ProvisioningAspects
from ccai.provisioning.cloudinit.bootstrapsecrets import (
    current_bootstrap_secrets
)
from ccai.provisioning.cloudprovisionerregistry import (
    CloudProvisionerRegistry
)
from ccai.provisioning.dependencygraph import build_dependency_graph
from ccai.provisioning.model.cloud._fake.fakecloudprovisioner import (
    FakeCloudProvisioner
)
from ccai.provisioning.model.cloud.cloudimage import CloudImage
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.cloudprovisioner import CloudProvisioner
from ccai.provisioning.model.cloud.cloudvenue import CloudVenue
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.cloud.provisioningplan import ProvisioningPlan
from ccai.provisioning.model.cloud.provisioningresult import (
    ProvisioningResult
)
from ccai.provisioning.model.cloud.validationresult import ValidationResult
from ccai.provisioning.provisioningapplyerror import ProvisioningApplyError
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.provisioningengine import ProvisioningEngine
from ccai.provisioning.state.provisioningstatestore import (
    ProvisioningStateStore
)


def _venue(name: str = "fake-a") -> CloudVenue:
    rtnval = CloudVenue(name=name, provider="mock", region="r",
                        credential="cred")
    return rtnval


def _engine(*provisioners: CloudProvisioner,
            state_root: Optional[Path] = None,
            spec: Optional[Dict[str, Any]] = None) -> ProvisioningEngine:
    registry = CloudProvisionerRegistry()
    for provisioner in provisioners:
        registry.register(name=provisioner.venue.name,
                          provisioner=provisioner)
    store = None
    if state_root is not None:
        store = ProvisioningStateStore(root=state_root)
    rtnval = ProvisioningEngine(
        spec=spec if spec is not None else {"apod": {"name": "lab"}},
        registry=registry, state_store=store)
    return rtnval


def _index_status(root: Path, runid: str) -> str:
    entries = yaml.safe_load((root / "index.yaml").read_text()) or []
    for entry in entries:
        if entry.get("runid") == runid:
            rtnval = str(entry.get("status"))
            return rtnval
    return ""


class _CountingFake(FakeCloudProvisioner):
    """
        The in-memory fake, counting apply() calls.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.apply_count = 0
        return

    def apply(self, *, aspects: Any) -> ProvisioningResult:
        self.apply_count += 1
        rtnval = super().apply(aspects=aspects)
        return rtnval


class _Scripted(CloudProvisioner):
    """
        A venue whose apply / destroy behaviour is scripted.
    """

    def __init__(self, *, name: str = "fake-a",
                 result: Optional[ProvisioningResult] = None,
                 fail_with: Optional[BaseException] = None,
                 destroy_fails: bool = False,
                 kinds: Optional[frozenset] = None,
                 inventory: Optional[List[ProvisionedResource]] = None,
                 secret: Optional[str] = None) -> None:
        super().__init__(venue=_venue(name), spec={})
        self._result = result if result is not None else ProvisioningResult()
        self._fail_with = fail_with
        self._destroy_fails = destroy_fails
        self._kinds = kinds
        self._inventory = inventory if inventory is not None else []
        self._secret = secret
        self.seen_runids: List[Optional[str]] = []
        self.destroyed = False
        return

    def validate(self, *, aspects: Any) -> ValidationResult:
        rtnval = ValidationResult(ok=True)
        return rtnval

    def plan(self, *, aspects: Any) -> ProvisioningPlan:
        self.seen_runids.append(getattr(aspects, "runid", None))
        rtnval = ProvisioningPlan(actions=[])
        return rtnval

    def apply(self, *, aspects: Any) -> ProvisioningResult:
        self.seen_runids.append(getattr(aspects, "runid", None))
        if self._secret is not None:
            current_bootstrap_secrets().record_generated_secret(
                key="{}/vm/admin_password".format(self.venue.name),
                value=self._secret)
        if self._fail_with is not None:
            raise self._fail_with
        rtnval = self._result
        return rtnval

    def _destroy_impl(self, *, aspects: Any) -> None:
        if self._destroy_fails:
            raise RuntimeError("delete refused")
        self.destroyed = True
        return

    def inventory(self, *, aspects: Any) -> List[ProvisionedResource]:
        rtnval = list(self._inventory)
        return rtnval

    def inventory_kinds(self) -> Optional[frozenset]:
        rtnval = self._kinds
        return rtnval


def test_venue_apply_runs_once_and_every_kind_reaches_results() -> None:
    """
        MYT-074: one venue apply per engine apply; instances, volumes and
        buckets are not dropped by the per-stage filters.
    """
    spec = {"resources": [{"kind": "network", "name": "n1"},
                          {"kind": "instance", "name": "i1"},
                          {"kind": "volume", "name": "v1"},
                          {"kind": "bucket", "name": "b1"}]}
    provisioner = _CountingFake(venue=_venue(), spec=spec)
    results = _engine(provisioner).apply(aspects=ProvisioningAspects(
        runid="r1"))

    kinds = {res.kind for res in results["fake-a"].created}
    assert kinds == {"network", "instance", "volume", "bucket"}
    assert provisioner.apply_count == 1
    return


def test_verify_skips_kinds_inventory_does_not_list() -> None:
    """
        MYT-075: a created DNS record is not "missing" when the venue's
        inventory cannot list DNS.
    """
    dns = ProvisionedResource(kind="dns", name="api", venue_id="z/api/A")
    provisioner = _Scripted(result=ProvisioningResult(created=[dns]),
                            kinds=frozenset({"instance"}))
    _engine(provisioner).apply(aspects=ProvisioningAspects(runid="r1"))
    return


def test_failed_stage_persists_state_and_marks_failed() -> None:
    """
        MYT-399 / D42 P3: the original exception propagates; state is
        persisted and the run is FAILED.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        engine = _engine(_Scripted(fail_with=RuntimeError("quota")),
                         state_root=root)
        with testbase.raises(RuntimeError):
            engine.apply(aspects=ProvisioningAspects())
        assert _index_status(root, engine.runid) == "failed"
        assert (root / engine.runid / "result.yaml").exists()
    return


def test_venue_errors_raise_apply_error_and_mark_failed() -> None:
    """
        MYT-400: a venue that reports errors never yields "applied".
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        result = ProvisioningResult(errors=[{"resource": "web",
                                             "error": "not launched"}])
        engine = _engine(_Scripted(result=result), state_root=root)
        with testbase.raises(ProvisioningApplyError) as caught:
            engine.apply(aspects=ProvisioningAspects())
        assert list(caught.exception.errors.keys()) == ["fake-a"]
        assert _index_status(root, engine.runid) == "failed"
    return


def test_engine_seeds_the_run_id_with_and_without_a_store() -> None:
    """
        MYT-589 / D42 P6: plan and apply always see the engine run id.
    """
    provisioner = _Scripted()
    engine = _engine(provisioner)
    engine.apply(aspects=ProvisioningAspects())
    assert provisioner.seen_runids == [engine.runid] * len(
        provisioner.seen_runids)
    assert len(provisioner.seen_runids) >= 2

    with tempfile.TemporaryDirectory() as tmp:
        provisioner = _Scripted()
        engine = _engine(provisioner, state_root=Path(tmp))
        engine.apply(aspects=ProvisioningAspects())
        assert provisioner.seen_runids[0] == engine.runid
    return


def test_destroy_sweeps_every_venue_then_raises() -> None:
    """
        D42 P3: one venue failing does not stop the next; the run is not
        marked destroyed.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        failing = _Scripted(name="venue-a", destroy_fails=True)
        healthy = _Scripted(name="venue-b")
        engine = _engine(failing, healthy, state_root=root)
        engine.apply(aspects=ProvisioningAspects())

        with testbase.raises(ProvisioningDestroyError) as caught:
            engine.destroy(aspects=ProvisioningAspects(confirm=True,
                                                       runid=engine.runid))
        assert healthy.destroyed is True
        assert [step for step, _ in caught.exception.failures] == \
            ["venue venue-a"]
        assert _index_status(root, engine.runid) != "destroyed"
    return


def test_generated_secrets_are_handed_over_once_and_not_persisted() -> None:
    """
        MYT-010: a venue-generated secret reaches the operator through the
        engine, once, and never the state store.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        engine = _engine(_Scripted(secret="S3cret!pw"), state_root=root)
        engine.apply(aspects=ProvisioningAspects())

        assert engine.take_generated_secrets() == {
            "fake-a/vm/admin_password": "S3cret!pw"}
        assert engine.take_generated_secrets() == {}
        for path in root.rglob("*"):
            if path.is_file():
                assert "S3cret!pw" not in path.read_text()
    return


def test_typed_cloud_instances_are_accepted() -> None:
    """
        MYT-766: the dependency graph and the instance lookup accept typed
        CloudInstance entries.
    """
    instance = CloudInstance(name="web1", profile_ref="default",
                             image=CloudImage(family="ubuntu",
                                              version="22.04",
                                              architecture="x86_64"),
                             size="t3.micro", subnet="s1")
    graph = build_dependency_graph(spec={"instances": [instance]})
    assert graph is not None
    engine = _engine(_Scripted(), spec={"apod": {"name": "lab"},
                                        "instances": [instance]})
    assert engine._instance_spec_for(name="web1") is instance
    return
