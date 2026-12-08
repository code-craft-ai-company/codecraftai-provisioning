"""
    .. module:: test_sunk
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Tests of the CoreWeave ``sub_mode='sunk'`` refusal without
                   SunkSettings and of the upgrade path for the removed
                   pre-1.8.0 in-venue bundle: destroy and inventory of its
                   ``sunk-*`` objects by run label (MYT-077, D81). The SUNK
                   Self-Service path is in test_sunk_cluster.py.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict

from ccai import testbase

from ccai.provisioning.venues.coreweave.cwerrors import CwValidationError
from ccai.provisioning.venues.coreweave.cwmanifestrenderer import (
    RUN_ID_LABEL
)

from ccai.tests.provisioning.venues.coreweave.testsupport import (
    MockKubernetesClient, make_gpu_job, make_provisioner, make_slurm_venue,
    make_spec
)


_SUNK_OBJECTS = [("StatefulSet", "sunk-mysql"),
                 ("Deployment", "sunk-slurmctld"),
                 ("DaemonSet", "sunk-slurmd")]


class _Confirm:
    """
        A minimal aspects stand-in carrying ``confirm=True``.
    """
    confirm = True


class _LabelledSpec:
    """
        A typed-spec stand-in carrying ``name`` and ``labels``.
    """

    def __init__(self, *, name: str, labels: Dict[str, str]) -> None:
        self.name = name
        self.labels = dict(labels)
        return


def _primitive(*, kube: MockKubernetesClient, kind: str) -> Any:
    """
        Return the mock primitive for a Sunk kind.
    """
    rtnval = {"StatefulSet": kube.statefulsets,
              "Deployment": kube.deployments,
              "DaemonSet": kube.daemonsets}[kind]
    return rtnval


def _sunk_provisioner(*, kube: MockKubernetesClient) -> Any:
    """
        Build a ``sub_mode='sunk'`` provisioner over a mock cluster.
    """
    spec = make_spec(jobs=[make_gpu_job()], sub_mode="sunk")
    rtnval = make_provisioner(spec=spec, venue=make_slurm_venue(),
                              kubernetes_client=kube)
    return rtnval


def _seed(*, kube: MockKubernetesClient, labels: Dict[str, str]) -> None:
    """
        Put the three Sunk objects in the mock cluster with ``labels``.
    """
    for kind, name in _SUNK_OBJECTS:
        _primitive(kube=kube, kind=kind).apply(
            spec=_LabelledSpec(name=name, labels=labels),
            namespace="default")
    return


# ----------------------------------------------------------------------
# validate: refusal (D49)
# ----------------------------------------------------------------------

def test_sunk_refusal_names_what_is_missing():
    """
        The sub_mode='sunk' refusal without SunkSettings names SunkSettings
        and what they carry (the Slurm submission settings), not the removed
        bundle.
    """
    with testbase.raises(CwValidationError) as caught:
        _sunk_provisioner(kube=MockKubernetesClient()).validate()
    message = str(caught.exception)
    assert "SunkSettings" in message
    assert "Slurm" in message
    assert "root-password" not in message
    assert "DaemonSet" not in message
    return


# ----------------------------------------------------------------------
# destroy: ownership (MYT-077)
# ----------------------------------------------------------------------

def test_destroy_sunk_keeps_same_named_objects_of_another_run():
    """
        destroy leaves a ``sunk-*`` object labelled for another run alone.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={RUN_ID_LABEL: "another-run"})

    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())

    for kind, name in _SUNK_OBJECTS:
        record = _primitive(kube=kube, kind=kind).get(name=name)
        assert record.labels[RUN_ID_LABEL] == "another-run"
    return


def test_destroy_sunk_keeps_unlabelled_objects():
    """
        destroy leaves a ``sunk-*`` object with no run-id label (one the
        operator made) alone, the slurmd DaemonSet included.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={"app": "operator"})

    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())

    for kind, name in _SUNK_OBJECTS:
        record = _primitive(kube=kube, kind=kind).get(name=name)
        assert record.name == name
    return


def test_destroy_sunk_with_nothing_applied_is_idempotent():
    """
        destroy of a bundle that is not there succeeds.
    """
    kube = MockKubernetesClient()
    _sunk_provisioner(kube=kube).destroy(aspects=_Confirm())
    assert kube._store == {}
    return


# ----------------------------------------------------------------------
# plan / inventory
# ----------------------------------------------------------------------

def test_plan_sunk_without_settings_names_sunk_settings():
    """
        plan of a sub_mode='sunk' spec without SunkSettings is refused with
        an error naming SunkSettings; nothing is planned (D81).
    """
    kube = MockKubernetesClient()
    with testbase.raises(CwValidationError) as caught:
        _sunk_provisioner(kube=kube).plan()
    assert "SunkSettings" in str(caught.exception)
    assert kube._store == {}
    return


def test_inventory_lists_the_sunk_bundle():
    """
        inventory lists the objects a pre-1.8.0 release applied for the run
        (run-labelled StatefulSet and DaemonSet as well as the Deployment)
        until destroy removes them (D81).
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={RUN_ID_LABEL: "run-0001"})
    inventory = _sunk_provisioner(kube=kube).inventory()

    listed = sorted((r.kind, r.name) for r in inventory)
    assert listed == sorted(_SUNK_OBJECTS)
    return


def test_inventory_skips_another_runs_daemonset():
    """
        inventory lists only objects carrying this run's run-id label.
    """
    kube = MockKubernetesClient()
    _seed(kube=kube, labels={RUN_ID_LABEL: "another-run"})
    inventory = _sunk_provisioner(kube=kube).inventory()
    assert inventory == []
    return
