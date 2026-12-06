"""
    .. module:: test_restv2_and_ownership
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Regression tests for the RunPod venue's REST v2 port
                   (restclient-runpod 2.x), run-scoped ownership and the
                   container start command.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import shlex
import shutil

from types import SimpleNamespace
from typing import Any, List

from ccai import testbase

from ccai.interfaces.cloudacceleratorspec import CloudAcceleratorSpec
from ccai.interfaces.sharedfsmountspec import SharedFsMountSpec
from ccai.interfaces.vpnjoinspec import VPNJoinSpec

from ccai.provisioning.model.workload.workloadjob import WorkloadJob

from ccai.provisioning.venues.runpod.rpcontainerstartrenderer import (
    RpContainerStartRenderer, TS_AUTHKEY_ENV
)
from ccai.provisioning.venues.runpod.rperrors import RpDestroyIncompleteError
from ccai.provisioning.venues.runpod.rpnaming import pod_name, run_pod_name
from ccai.provisioning.venues.runpod.rpsidecartag import RpSidecarTag
from ccai.provisioning.venues.runpod.runpodworkloadspec import (
    RunpodWorkloadSpec
)

from ccai.tests.provisioning.venues.runpod.testsupport import (
    FakePod, MockRunpodClient, MockVpnControlPlane, TEST_DATA_CENTER,
    make_gpu_job, make_provisioner, make_spec
)


class _Confirm:
    """
        A minimal aspects stand-in carrying ``confirm=True``.
    """
    confirm = True


def _run_spec(run_id: str) -> RunpodWorkloadSpec:
    """
        Build a one-job, one-volume spec for a run id.

        :param run_id: The run identifier.

        :returns: The spec.
    """
    rtnval = RunpodWorkloadSpec(
        run_id=run_id, data_center_id=TEST_DATA_CENTER,
        jobs=[make_gpu_job(name="job")],
        network_volumes=[{"name": "data", "size_gb": 100}])
    return rtnval


def _recording_client() -> Any:
    """
        Build a mock client that records every launch spec.

        :returns: ``(client, launched)``.
    """
    client = MockRunpodClient()
    launched: List[Any] = []
    original = client.launch_pod

    def recording_launch(*, spec: Any, aspects: Any = None) -> Any:
        launched.append(spec)
        rtnval = original(spec=spec, aspects=aspects)
        return rtnval

    client.launch_pod = recording_launch
    return client, launched


def test_runs_sharing_a_run_id_prefix_do_not_share_pods_or_volumes():
    """
        MYT-089: runs 'training-run-17' and 'training-run-18' each launch
        their own pod, and destroying one leaves the other's pod and volume.
    """
    client = MockRunpodClient()
    run_a = make_provisioner(spec=_run_spec("training-run-17"),
                             runpod_client=client)
    run_b = make_provisioner(spec=_run_spec("training-run-18"),
                             runpod_client=client)
    run_a.apply()
    run_b.apply()
    assert client.launch_count == 2

    run_b.destroy(aspects=_Confirm())
    assert len(client.list_pods()) == 1
    assert len(client.list_network_volumes()) == 1
    return


def test_legacy_named_pod_recorded_by_the_run_is_still_matched():
    """
        MYT-089 (D42 P1): a pod named the legacy '<workload>-<run-id[:8]>'
        way is still matched when this run's sidecar records its id.
    """
    run_id = "legacy-run-0001"
    spec = RunpodWorkloadSpec(run_id=run_id, data_center_id=TEST_DATA_CENTER,
                              jobs=[make_gpu_job(name="job")])
    legacy = FakePod(pod_id="pod-legacy-1",
                     name=pod_name(workload_name="job",
                                   run_id_short=run_id[0:8]))
    foreign = FakePod(pod_id="pod-foreign-1",
                      name=pod_name(workload_name="job",
                                    run_id_short=run_id[0:8]))
    sidecar = RpSidecarTag(runid=run_id)
    sidecar.write(neutral_tags={}, pod_id="pod-legacy-1")

    client = MockRunpodClient(pods=[foreign, legacy])
    provisioner = make_provisioner(spec=spec, runpod_client=client)
    try:
        provisioner.destroy(aspects=_Confirm())
    finally:
        shutil.rmtree(os.path.dirname(sidecar.path), ignore_errors=True)

    remaining = [pod.pod_id for pod in client.list_pods()]
    assert remaining == ["pod-foreign-1"]
    return


def test_destroy_sweeps_every_pod_then_reports_failures():
    """
        MYT-089 / D42 P3: a failing stop does not abort destroy: every other
        resource is removed, then the failure is raised.
    """
    spec = make_spec(jobs=[make_gpu_job(name="a"), make_gpu_job(name="b")],
                     network_volumes=[{"name": "data", "size_gb": 10}])
    client = MockRunpodClient()
    provisioner = make_provisioner(spec=spec, runpod_client=client)
    provisioner.apply()

    failing_id = run_pod_name(workload_name="a", run_id=spec.run_id)
    original_stop = client.stop_pod

    def failing_stop(*, pod_id: str, aspects: Any = None) -> Any:
        for pod in client.list_pods():
            if pod.pod_id == pod_id and pod.name == failing_id:
                raise RuntimeError("stop refused")
        rtnval = original_stop(pod_id=pod_id, aspects=aspects)
        return rtnval

    client.stop_pod = failing_stop

    with testbase.raises(RpDestroyIncompleteError) as caught:
        provisioner.destroy(aspects=_Confirm())

    assert failing_id in str(caught.exception)
    assert [pod.name for pod in client.list_pods()] == [failing_id]
    assert len(client.list_network_volumes()) == 0
    return


def test_start_command_preserves_argv():
    """
        MYT-426: the exec line re-parses to the declared argv.
    """
    argv = ["python", "-c", "print('hello world'); import os"]
    job = WorkloadJob(name="job", image="img:1", command=argv)
    script = RpContainerStartRenderer().render(workload=job, vpn_join=None)
    exec_line = [ln for ln in script.splitlines()
                 if ln.startswith("exec ")][0]
    assert shlex.split(exec_line)[1:] == argv, exec_line
    return


def test_auth_key_travels_in_the_pod_environment_not_the_start_command():
    """
        MYT-426 (D42): the Tailscale auth key is passed in the pod
        environment, read and unset by the start script, and never appears
        in the start command.
    """
    vpn_join = VPNJoinSpec(provider="tailscale",
                           control_plane_credential="ts-cred",
                           hostname_template="trainer-pod")
    spec = make_spec(jobs=[make_gpu_job()], vpn_joins={"trainer": vpn_join})
    client, launched = _recording_client()
    vpn = MockVpnControlPlane()
    make_provisioner(spec=spec, runpod_client=client,
                     vpn_control_plane=vpn).apply()

    launch_spec = launched[0]
    authkey = launch_spec.env.get(TS_AUTHKEY_ENV)
    assert authkey is not None and len(authkey) > 0
    assert authkey not in launch_spec.container_start_command
    assert "unset {}".format(TS_AUTHKEY_ENV) in \
        launch_spec.container_start_command
    return


def test_start_command_is_a_single_sh_c_invocation():
    """
        MYT-426: the start script is sent as ``sh -c '<script>'`` so it runs
        whether RunPod splits the v2 ``args`` into argv or hands it to a
        shell.
    """
    client, launched = _recording_client()
    make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                     runpod_client=client).apply()

    argv = shlex.split(launched[0].container_start_command)
    assert argv[0:2] == ["sh", "-c"]
    assert len(argv) == 3
    assert argv[2].startswith("#!/bin/sh")
    return


def test_validate_accepts_a_rest_v2_gpu_type_record():
    """
        NEW-C2: REST v2 GPU-type records carry the Secure Cloud flag and no
        per-data-center lists; validate accepts one that offers Secure Cloud.
    """
    v2_gpu = SimpleNamespace(gpu_type_id="NVIDIA H100 80GB HBM3",
                             secure_data_centers=[],
                             community_data_centers=[],
                             secure_cloud=True, community_cloud=True,
                             offers_secure_cloud=True,
                             offers_community_cloud=True)
    client = MockRunpodClient(gpu_types=[v2_gpu])
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   runpod_client=client)
    result = provisioner.validate()
    assert result.ok is True
    return


def test_multi_volume_launch_passes_mount_paths_and_data_center():
    """
        NEW-C2: REST v2 needs a mount path per network volume and the
        volumes' data center.
    """
    accelerator = CloudAcceleratorSpec(kind="GPU", model="H100_SXM",
                                       count=1, memory_gb=80)
    job = WorkloadJob(
        name="trainer", image="trainer:1.0", command=["python", "t.py"],
        accelerators=[accelerator],
        shared_fs_mounts=[
            SharedFsMountSpec(filesystem_name="data",
                              target_instance="trainer", mount_path="/data"),
            SharedFsMountSpec(filesystem_name="ckpt",
                              target_instance="trainer", mount_path="/ckpt"),
        ])
    spec = make_spec(jobs=[job],
                     network_volumes=[{"name": "data", "size_gb": 100},
                                      {"name": "ckpt", "size_gb": 100}])
    client, launched = _recording_client()
    make_provisioner(spec=spec, runpod_client=client).apply()

    launch_spec = launched[0]
    assert sorted(launch_spec.volume_mount_paths.values()) == \
        ["/ckpt", "/data"]
    assert launch_spec.data_center_ids == [TEST_DATA_CENTER]
    return


def test_inventory_reports_the_v2_pod_status():
    """
        NEW-C2: inventory reads the REST v2 ``status`` (``desired_status``
        is only a deprecated alias in restclient-runpod 2.x).
    """
    client = MockRunpodClient()
    provisioner = make_provisioner(spec=make_spec(jobs=[make_gpu_job()]),
                                   runpod_client=client)
    provisioner.apply()

    pods = [r for r in provisioner.inventory() if r.kind == "Pod"]
    assert pods[0].attributes.get("status") == "RUNNING"
    return
