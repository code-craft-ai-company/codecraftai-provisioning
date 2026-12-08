"""
    .. module:: test_sunk_cluster
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Tests of the CoreWeave ``sub_mode='sunk'`` SUNK
                   Self-Service path (D80): SunkCluster and SCIM Secret
                   rendering, the readiness wait, Slurm job submission
                   through slurmrestd with a JWT, destroy, and that no
                   secret reaches a log line, an error or a result.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib
import hmac
import json

from typing import Any, Dict

import requests

from ccai import testbase

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes

from ccai.provisioning.model.cloud.plannedactionintent import (
    PlannedActionIntent
)
from ccai.provisioning.model.workload.workloadjob import WorkloadJob
from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)
from ccai.provisioning.venues.coreweave.cwerrors import (
    CwConflictError, CwSlurmSubmitError, CwSunkClusterError,
    CwSunkTimeoutError, CwValidationError
)
from ccai.provisioning.venues.coreweave.cwslurmrest import SlurmRestClient
from ccai.provisioning.venues.coreweave.cwmanifestrenderer import (
    RUN_ID_LABEL
)
from ccai.provisioning.venues.coreweave.cwslurmrest import mint_slurm_jwt
from ccai.provisioning.venues.coreweave.cwsunkrenderer import (
    CwSunkRenderer, pyxis_image_reference
)
from ccai.provisioning.venues.coreweave.cwsunksettings import SunkNodeGroup

from ccai.tests.provisioning.venues.coreweave.sunkfakes import (
    CALLER_JWT, CapturedLogs, FakeResponse, FakeSlurmSession, JWT_SIGNING_KEY,
    RESTD_URL, SCIM_TOKEN, SUNK_PREFIX, connection_error, make_sunk_settings,
    make_sunk_world
)
from ccai.tests.provisioning.venues.coreweave.testsupport import (
    make_gpu_job, make_service
)


_CLUSTER_PATH = "{}/namespaces/default/sunkclusters/ccai-slurm".format(
    SUNK_PREFIX)
_SCIM_PATH = "/api/v1/namespaces/default/secrets/ccai-slurm-nsscache-scim-secret"
_RECORD_PATH = "/api/v1/namespaces/default/configmaps/ccai-slurm-ccai-slurm-jobs"
_JWT_PATH = "/api/v1/namespaces/default/secrets/ccai-slurm-jwt-secret"
_FORBIDDEN = (SCIM_TOKEN, CALLER_JWT, JWT_SIGNING_KEY.decode("ascii"),
              base64.b64encode(JWT_SIGNING_KEY).decode("ascii"),
              base64.b64encode(SCIM_TOKEN.encode("ascii")).decode("ascii"))


class _Confirm:
    """
        A minimal aspects stand-in carrying ``confirm=True``.
    """
    confirm = True


def _fast(**overrides: Any) -> AspectsKubernetes:
    """
        AspectsKubernetes with a short readiness wait.
    """
    values: Dict[str, Any] = {"completion_timeout": 5.0,
                              "completion_interval": 0.0,
                              "timeout_seconds": 7.0}
    values.update(overrides)
    rtnval = AspectsKubernetes(**values)
    return rtnval


def _assert_no_secret(text: str) -> None:
    """
        Assert that none of the test secrets appears in ``text``.
    """
    for secret in _FORBIDDEN:
        assert secret not in text, "a secret leaked"
    return


def _decode_jwt(token: str) -> Dict[str, Any]:
    """
        Verify an HS256 token with the test signing key and return its
        claims.
    """
    header_b64, claims_b64, signature_b64 = token.split(".")

    def _unb64(text: str) -> bytes:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    expected = hmac.new(JWT_SIGNING_KEY,
                        "{}.{}".format(header_b64, claims_b64).encode("ascii"),
                        hashlib.sha256).digest()
    assert hmac.compare_digest(expected, _unb64(signature_b64))
    assert json.loads(_unb64(header_b64)) == {"alg": "HS256", "typ": "JWT"}
    rtnval = json.loads(_unb64(claims_b64))
    return rtnval


# ----------------------------------------------------------------------
# rendering
# ----------------------------------------------------------------------

def test_render_sunk_cluster_uses_the_documented_resource():
    """
        The SunkCluster carries the documented apiVersion/kind, the run-id
        label, spec.nodes, login groups and restd enabled; unset optional
        fields are left out.
    """
    manifest = CwSunkRenderer().render_sunk_cluster(
        settings=make_sunk_settings(), namespace="tenant-slurm",
        run_id="run-0001")

    assert manifest["apiVersion"] == "sunk.coreweave.com/v1alpha1"
    assert manifest["kind"] == "SunkCluster"
    assert manifest["metadata"] == {"name": "ccai-slurm",
                                    "namespace": "tenant-slurm",
                                    "labels": {RUN_ID_LABEL: "run-0001"}}
    spec = manifest["spec"]
    assert spec["nodes"] == [
        {"name": "control-plane", "instanceType": "cd-gp-a192-genoa",
         "count": 2, "controlPlane": True},
        {"name": "gpu", "instanceType": "gd-8xh100ib-i128", "count": 4,
         "controlPlane": False}]
    assert spec["features"] == {"restd": {"enabled": True}}
    assert spec["login"] == {"groups": [{"name": "slurm-users"}]}
    for absent in ("sunkVersion", "slurmVersion", "slurmConfig"):
        assert absent not in spec
    return


def test_render_sunk_cluster_carries_versions_config_and_spot():
    """
        Versions, slurmConfig and a spot compute class are rendered when set.
    """
    settings = make_sunk_settings(
        sunk_version="8.3.0", slurm_version="25.11",
        slurm_config={"TopologyPlugin": "topology/block"},
        nodes=[SunkNodeGroup(name="cp", instance_type="epyc", count=1,
                             control_plane=True),
               SunkNodeGroup(name="spot", instance_type="h100", count=2,
                             compute_class="spot")])
    spec = CwSunkRenderer().render_sunk_cluster(
        settings=settings, namespace="default", run_id="r")["spec"]
    assert spec["sunkVersion"] == "8.3.0"
    assert spec["slurmVersion"] == "25.11"
    assert spec["slurmConfig"] == {"TopologyPlugin": "topology/block"}
    assert spec["nodes"][1]["computeClass"] == "spot"
    assert "computeClass" not in spec["nodes"][0]
    return


def test_render_sunk_cluster_holds_no_secret():
    """
        The SunkCluster manifest (the object that may be shown or logged)
        holds none of the settings' secrets.
    """
    settings = make_sunk_settings(scim_token=SCIM_TOKEN, jwt_token=CALLER_JWT)
    manifest = CwSunkRenderer().render_sunk_cluster(
        settings=settings, namespace="default", run_id="r")
    _assert_no_secret(json.dumps(manifest))
    return


def test_render_scim_secret_names_and_labels_the_secret():
    """
        The SCIM Secret uses the documented name and key, carries the
        run-id label and the base64 token; no token means no Secret.
    """
    renderer = CwSunkRenderer()
    manifest = renderer.render_scim_secret(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN),
        namespace="default", run_id="run-0001")
    assert manifest["kind"] == "Secret"
    assert manifest["metadata"]["name"] == "ccai-slurm-nsscache-scim-secret"
    assert manifest["metadata"]["labels"] == {RUN_ID_LABEL: "run-0001"}
    decoded = base64.b64decode(manifest["data"]["nsscache-scim-auth-token"])
    assert decoded == SCIM_TOKEN.encode("ascii")

    assert renderer.render_scim_secret(settings=make_sunk_settings(),
                                       namespace="default",
                                       run_id="r") is None
    return


def test_render_job_submission_body():
    """
        A WorkloadJob becomes a job_submit_req: a Pyxis srun script and the
        job fields (name, environment with PATH, working directory, node
        count, GPU TRES, run-id comment).
    """
    job = WorkloadJob(name="trainer", image="ghcr.io/org/train:1.2",
                      command=["python", "train.py", "--lr", "0.1 x"],
                      env={"WANDB_MODE": "offline"}, replicas=2,
                      accelerators=make_gpu_job().accelerators)
    body = CwSunkRenderer().render_job_submission(
        job=job, settings=make_sunk_settings(job_partition="gpu"),
        run_id="run-0001")

    assert body["script"] == (
        "#!/bin/bash\nset -euo pipefail\n"
        "srun '--container-image=ghcr.io#org/train:1.2' python train.py "
        "--lr '0.1 x'\n")
    job_desc = body["job"]
    assert job_desc["name"] == "trainer"
    assert job_desc["environment"][0] == "WANDB_MODE=offline"
    assert job_desc["environment"][1].startswith("PATH=")
    assert job_desc["current_working_directory"] == "/tmp"
    assert job_desc["nodes"] == "2"
    assert job_desc["tres_per_node"] == "gres/gpu=8"
    assert job_desc["partition"] == "gpu"
    assert job_desc["comment"] == "codecraftai-run-id=run-0001"
    assert "account" not in job_desc
    return


def test_pyxis_image_reference_rules():
    """
        A registry host is separated with '#'; Docker Hub names and paths
        pass through.
    """
    assert pyxis_image_reference("nvcr.io/nvidia/pytorch:24.01-py3") == \
        "nvcr.io#nvidia/pytorch:24.01-py3"
    assert pyxis_image_reference("localhost:5000/img") == "localhost:5000#img"
    assert pyxis_image_reference("ubuntu:24.04") == "ubuntu:24.04"
    assert pyxis_image_reference("library/ubuntu") == "library/ubuntu"
    assert pyxis_image_reference("/mnt/home/u/img.sqsh") == \
        "/mnt/home/u/img.sqsh"
    return


def test_minted_jwt_is_hs256_with_slurm_claims():
    """
        The minted token verifies with the key and carries iat/exp/sun.
    """
    token = mint_slurm_jwt(signing_key=JWT_SIGNING_KEY, user="ccai",
                           lifespan_seconds=900, now=1000)
    assert _decode_jwt(token) == {"iat": 1000, "exp": 1900, "sun": "ccai"}
    return


# ----------------------------------------------------------------------
# validation
# ----------------------------------------------------------------------

def test_validate_accepts_a_sunk_spec_with_settings():
    """
        A complete sub_mode='sunk' spec validates; existing node pools are
        not matched (SUNK creates its own).
    """
    provisioner, _, _, _ = make_sunk_world()
    assert provisioner.validate().ok is True
    return


def test_settings_validation_lists_every_problem():
    """
        Missing control plane, count 0, a bad name, plain http and a
        missing user are all named in one error.
    """
    settings = make_sunk_settings(
        nodes=[SunkNodeGroup(name="GPU_bad", instance_type="h100", count=0)],
        restd_url="http://slurm.internal:6820", slurm_user=None)
    provisioner, _, _, _ = make_sunk_world(settings=settings)
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    message = str(caught.exception)
    assert "control_plane=True" in message
    assert "count must be at least 1" in message
    assert "'GPU_bad'" in message
    assert "plain http" in message
    assert "slurm_user is required" in message
    return


def test_settings_allow_http_only_with_the_explicit_opt_out():
    """
        allow_insecure_http=True accepts an http restd_url (D2 opt-out).
    """
    settings = make_sunk_settings(restd_url="http://slurm.internal:6820",
                                  allow_insecure_http=True)
    provisioner, _, _, _ = make_sunk_world(settings=settings)
    assert provisioner.validate().ok is True
    return


def test_settings_need_restd_only_when_jobs_are_declared():
    """
        A cluster-only spec (no jobs) needs no slurmrestd settings.
    """
    settings = make_sunk_settings(restd_url=None, slurm_user=None)
    provisioner, _, _, _ = make_sunk_world(settings=settings, jobs=[])
    assert provisioner.validate().ok is True
    return


def test_validate_rejects_services_and_commandless_jobs_in_sunk():
    """
        Services and jobs without a command cannot run as Slurm batch jobs.
    """
    provisioner, _, _, _ = make_sunk_world(
        jobs=[WorkloadJob(name="idle", image="ubuntu:24.04")])
    provisioner.spec.services.append(make_service())
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    message = str(caught.exception)
    assert "services are not supported" in message
    assert "'idle': a command is required" in message
    return


def test_validate_rejects_duplicate_job_names_and_bad_secret_name():
    """
        Duplicate job names (re-apply matches jobs by name) and a
        jwt_secret_name that is not a Secret name are refused.
    """
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(jwt_secret_name="../../nodes"),
        jobs=[make_gpu_job(), make_gpu_job()])
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    assert "DUPLICATES: trainer" in str(caught.exception)

    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(jwt_secret_name="../../nodes"))
    with testbase.raises(CwValidationError) as caught:
        provisioner.validate()
    assert "jwt_secret_name" in str(caught.exception)
    return


def test_apply_checks_the_settings_before_touching_the_cluster():
    """
        apply without validate still refuses a plain-http restd_url (the
        token would travel in clear text) before any request.
    """
    provisioner, kube, api, session = make_sunk_world(
        settings=make_sunk_settings(restd_url="http://slurm.internal"))
    with testbase.raises(CwValidationError):
        provisioner.apply(aspects=_fast())
    assert api.calls == []
    assert session.calls == []
    assert len(kube._store) == 0
    return


def test_slurm_client_repr_hides_the_token():
    """
        repr(SlurmRestClient) does not show the token.
    """
    client = SlurmRestClient(base_url=RESTD_URL, api_version="v0.0.44",
                             user="ccai", token=CALLER_JWT,
                             session=FakeSlurmSession())
    _assert_no_secret(repr(client))
    return


def test_settings_repr_hides_secrets():
    """
        repr(SunkSettings) shows neither token.
    """
    settings = make_sunk_settings(scim_token=SCIM_TOKEN, jwt_token=CALLER_JWT)
    _assert_no_secret(repr(settings))
    assert "***" in repr(settings)
    return


# ----------------------------------------------------------------------
# apply
# ----------------------------------------------------------------------

def test_apply_creates_secret_and_cluster_waits_and_submits():
    """
        apply creates the run-labelled SCIM Secret and SunkCluster, waits
        for Ready, then submits the job through slurmrestd with a JWT
        minted from the cluster's signing key, and reports its id/state.
    """
    provisioner, _, api, session = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    api.ready_after = 3

    result = provisioner.apply(aspects=_fast())

    secret = api.objects[_SCIM_PATH]
    assert secret["metadata"]["labels"] == {RUN_ID_LABEL: "run-0001"}
    cluster = api.objects[_CLUSTER_PATH]
    assert cluster["metadata"]["labels"] == {RUN_ID_LABEL: "run-0001"}
    assert len(api.methods(method="GET", contains="/sunkclusters/")) >= 3

    posts = session.posts()
    assert len(posts) == 1
    assert posts[0]["url"] == RESTD_URL + "/slurm/v0.0.44/job/submit"
    headers = posts[0]["headers"]
    assert headers["X-SLURM-USER-NAME"] == "ccai"
    claims = _decode_jwt(headers["X-SLURM-USER-TOKEN"])
    assert claims["sun"] == "ccai"
    assert claims["exp"] - claims["iat"] == 900
    assert posts[0]["json"]["job"]["name"] == "trainer"

    kinds = [(r.kind, r.name) for r in result.created]
    assert kinds == [("Namespace", "default"),
                     ("Secret", "ccai-slurm-nsscache-scim-secret"),
                     ("SunkCluster", "ccai-slurm"),
                     ("ConfigMap", "ccai-slurm-ccai-slurm-jobs"),
                     ("SlurmJob", "trainer")]
    record = api.objects[_RECORD_PATH]
    assert record["metadata"]["labels"] == {RUN_ID_LABEL: "run-0001"}
    assert json.loads(record["data"]["jobs.json"]) == {
        "run_id": "run-0001", "jobs": {"trainer": 4100}}
    job = result.created[-1]
    assert job.venue_id == "4100"
    assert job.attributes["job_id"] == 4100
    assert job.attributes["job_state"] == ["PENDING"]
    assert job.attributes["submitted"] is True
    return


def test_apply_forwards_the_aspects_timeout():
    """
        The aspects' timeout_seconds reaches every Kubernetes and slurmrestd
        request (D31).
    """
    provisioner, _, api, session = make_sunk_world()
    provisioner.apply(aspects=_fast(timeout_seconds=11.0))
    assert {c["timeout_seconds"] for c in api.calls} == {11.0}
    assert {c["timeout"] for c in session.calls} == {11.0}
    return


def test_apply_uses_a_caller_supplied_jwt_without_reading_the_key():
    """
        With jwt_token set the token is sent as given and the signing-key
        Secret is never read.
    """
    provisioner, _, api, session = make_sunk_world(
        settings=make_sunk_settings(jwt_token=CALLER_JWT),
        seed_jwt_key=False)
    provisioner.apply(aspects=_fast())
    assert session.posts()[0]["headers"]["X-SLURM-USER-TOKEN"] == CALLER_JWT
    assert api.methods(method="GET", contains="jwt-secret") == []
    return


def test_reapply_creates_and_submits_nothing_twice():
    """
        A second apply reuses the run's Secret, SunkCluster and job (found
        by name and run-id comment): no second POST anywhere.
    """
    provisioner, _, api, session = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    provisioner.apply(aspects=_fast())
    result = provisioner.apply(aspects=_fast())

    assert len(api.methods(method="POST")) == 3
    assert len(session.posts()) == 1
    job = result.created[-1]
    assert (job.attributes["job_id"], job.attributes["submitted"]) == \
        (4100, False)
    return


def test_apply_refuses_a_foreign_sunk_cluster_of_the_same_name():
    """
        A same-named SunkCluster not labelled for the run is not adopted.
    """
    provisioner, _, api, session = make_sunk_world()
    api.seed_sunk_cluster(namespace="default", name="ccai-slurm",
                          labels={RUN_ID_LABEL: "another-run"})
    with testbase.raises(CwConflictError):
        provisioner.apply(aspects=_fast())
    assert session.calls == []
    return


def test_apply_refuses_when_another_sunk_cluster_is_active():
    """
        Only one SunkCluster may be active per cluster: apply refuses
        before creating a second one.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.seed_sunk_cluster(namespace="tenant-slurm", name="theirs")
    with testbase.raises(CwConflictError) as caught:
        provisioner.apply(aspects=_fast())
    assert "tenant-slurm/theirs" in str(caught.exception)
    assert api.methods(method="POST") == []
    return


def test_apply_refuses_a_foreign_scim_secret():
    """
        A same-named Secret without the run label is not overwritten and
        no SunkCluster is created.
    """
    provisioner, _, api, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    api.seed_secret(namespace="default",
                    name="ccai-slurm-nsscache-scim-secret",
                    data={"nsscache-scim-auth-token": b"operator-owned"})
    with testbase.raises(CwConflictError) as caught:
        provisioner.apply(aspects=_fast())
    _assert_no_secret(str(caught.exception))
    assert api.methods(method="POST") == []
    return


def test_apply_reports_a_missing_sunk_cluster_api():
    """
        Without the SunkCluster CRD (404 on the collection) apply fails with
        a clear CwSunkClusterError and creates nothing.
    """
    provisioner, _, api, session = make_sunk_world()
    api.crd_missing = True
    with testbase.raises(CwSunkClusterError) as caught:
        provisioner.apply(aspects=_fast())
    assert "sunkclusters.sunk.coreweave.com" in str(caught.exception)
    assert caught.exception.__context__ is None
    assert api.methods(method="POST") == []
    assert session.calls == []
    return


# ----------------------------------------------------------------------
# readiness
# ----------------------------------------------------------------------

def test_readiness_timeout_names_pending_conditions_and_submits_nothing():
    """
        A cluster that never becomes Ready raises CwSunkTimeoutError after
        aspects.completion_timeout, naming the pending conditions; no job
        is submitted.
    """
    provisioner, _, api, session = make_sunk_world()
    api.ready_after = None
    with testbase.raises(CwSunkTimeoutError) as caught:
        provisioner.apply(aspects=_fast(completion_timeout=0.05,
                                        completion_interval=0.01))
    message = str(caught.exception)
    assert "aspects.completion_timeout" in message
    assert "NodePools not at target: [gpu]" in message
    assert session.calls == []
    return


def test_readiness_fails_fast_when_the_operator_refuses_the_cluster():
    """
        ValidationSucceeded=False is a CwSunkClusterError at once, with the
        operator's message.
    """
    provisioner, _, api, session = make_sunk_world()
    api.status_override = {"conditions": [
        {"type": "Ready", "status": "False", "reason": "Bootstrapping"},
        {"type": "ValidationSucceeded", "status": "False", "reason": "Error",
         "message": "another SunkCluster is active"}]}
    with testbase.raises(CwSunkClusterError) as caught:
        provisioner.apply(aspects=_fast(completion_timeout=60.0))
    assert "another SunkCluster is active" in str(caught.exception)
    assert session.calls == []
    return


# ----------------------------------------------------------------------
# submission failures
# ----------------------------------------------------------------------

def test_submit_slurm_error_is_reported_once_without_the_token():
    """
        slurmrestd's errors[] become a CwSlurmSubmitError naming the Slurm
        error; the POST is not retried and the token is not in the message.
    """
    session = FakeSlurmSession()
    session.submit_response = FakeResponse(status_code=200, payload={
        "errors": [{"error": "Invalid account", "error_number": 2045,
                    "description": "Invalid account or account/partition "
                                   "combination specified"}]})
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(jwt_token=CALLER_JWT), session=session)
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast(max_attempts=3))
    message = str(caught.exception)
    assert "Invalid account" in message
    assert "/slurm/v0.0.44/job/submit" in message
    _assert_no_secret(message)
    assert len(session.posts()) == 1
    return


def test_submit_http_failure_is_reported():
    """
        A non-2xx answer without errors[] is reported with its status.
    """
    session = FakeSlurmSession()
    session.submit_response = FakeResponse(status_code=500,
                                           payload={"detail": "boom"})
    provisioner, _, _, _ = make_sunk_world(session=session)
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast())
    assert "STATUS: 500" in str(caught.exception)
    return


def test_submit_connection_failure_drops_the_request_and_token():
    """
        A connection failure is a CwSlurmSubmitError that carries neither
        the token nor the requests exception (whose request holds it).
    """
    session = FakeSlurmSession()
    session.raise_on["POST"] = connection_error()
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(jwt_token=CALLER_JWT), session=session)
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast(max_attempts=3))
    error = caught.exception
    _assert_no_secret(str(error))
    assert error.__context__ is None
    assert error.__cause__ is None
    assert len(session.posts()) == 1
    return


def test_missing_signing_key_names_the_secret_not_a_value():
    """
        Without the JWT signing-key Secret, submission fails naming the
        Secret and key, before any slurmrestd call.
    """
    provisioner, _, _, session = make_sunk_world(seed_jwt_key=False)
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast())
    message = str(caught.exception)
    assert "default/ccai-slurm-jwt-secret" in message
    assert "jwt.key" in message
    assert session.calls == []
    return


# ----------------------------------------------------------------------
# plan / inventory
# ----------------------------------------------------------------------

def test_plan_creates_then_skips_after_apply():
    """
        plan reports CREATE for the Secret, SunkCluster and job, and only
        SKIP after apply.
    """
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    fresh = provisioner.plan(aspects=_fast())
    planned = [(a.resource_kind, a.resource_name, a.intent)
               for a in fresh.actions if a.resource_kind != "Namespace"]
    create = PlannedActionIntent.CREATE.value
    assert planned == [("Secret", "ccai-slurm-nsscache-scim-secret", create),
                       ("SunkCluster", "ccai-slurm", create),
                       ("ConfigMap", "ccai-slurm-ccai-slurm-jobs", create),
                       ("SlurmJob", "trainer", create)]

    provisioner.apply(aspects=_fast())
    again = provisioner.plan(aspects=_fast())
    for action in again.actions:
        assert action.intent == PlannedActionIntent.SKIP.value
    return


def test_inventory_lists_the_cluster_and_secret():
    """
        inventory lists the run's SunkCluster with its Ready state and the
        run's SCIM Secret (no data).
    """
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    provisioner.apply(aspects=_fast())
    inventory = provisioner.inventory(aspects=_fast())
    listed = {(r.kind, r.name): r.attributes for r in inventory}
    assert listed[("SunkCluster", "ccai-slurm")]["ready"] is True
    assert listed[("Secret", "ccai-slurm-nsscache-scim-secret")] == {}
    assert listed[("ConfigMap", "ccai-slurm-ccai-slurm-jobs")] == {}
    _assert_no_secret(repr([r.attributes for r in inventory]))
    return


# ----------------------------------------------------------------------
# destroy
# ----------------------------------------------------------------------

def test_destroy_removes_everything_apply_created_and_is_idempotent():
    """
        destroy deletes the run's SunkCluster and SCIM Secret; the
        operator's JWT Secret stays; a second destroy succeeds.
    """
    provisioner, kube, api, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    provisioner.apply(aspects=_fast())

    provisioner.destroy(aspects=_Confirm())
    assert _CLUSTER_PATH not in api.objects
    assert _SCIM_PATH not in api.objects
    assert list(api.objects.keys()) == [_JWT_PATH]

    provisioner.destroy(aspects=_Confirm())
    assert len(kube._store) == 0
    return


def test_destroy_removes_the_secret_even_without_a_token_now():
    """
        A run-labelled SCIM Secret from an earlier apply is deleted even if
        the settings no longer carry the token.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.seed_secret(namespace="default",
                    name="ccai-slurm-nsscache-scim-secret",
                    data={"nsscache-scim-auth-token": b"x"},
                    labels={RUN_ID_LABEL: "run-0001"})
    provisioner.destroy(aspects=_Confirm())
    assert _SCIM_PATH not in api.objects
    return


def test_destroy_keeps_objects_not_labelled_for_the_run():
    """
        A SunkCluster and Secret of the run's names without its label stay.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.seed_sunk_cluster(namespace="default", name="ccai-slurm",
                          labels={RUN_ID_LABEL: "another-run"})
    api.seed_secret(namespace="default",
                    name="ccai-slurm-nsscache-scim-secret",
                    data={"nsscache-scim-auth-token": b"x"})
    provisioner.destroy(aspects=_Confirm())
    assert _CLUSTER_PATH in api.objects
    assert _SCIM_PATH in api.objects
    assert api.methods(method="DELETE") == []
    return


# ----------------------------------------------------------------------
# secrets never logged
# ----------------------------------------------------------------------

def test_no_secret_reaches_logs_results_or_plans():
    """
        Over plan, apply, inventory and destroy, no token, key or their
        base64 form appears in any log line, result or plan.
    """
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    with CapturedLogs() as logs:
        plan = provisioner.plan(aspects=_fast())
        result = provisioner.apply(aspects=_fast())
        inventory = provisioner.inventory(aspects=_fast())
        provisioner.destroy(aspects=_Confirm())

    assert "Submitted Slurm job trainer as job id 4100." in logs.text()
    _assert_no_secret(logs.text())
    _assert_no_secret(repr([(a.resource_kind, a.resource_name, a.diff)
                            for a in plan.actions]))
    _assert_no_secret(repr([(r.kind, r.name, r.venue_id, r.attributes)
                            for r in list(result.created) + inventory]))
    return


# ----------------------------------------------------------------------
# review fixes (D80 follow-up)
# ----------------------------------------------------------------------

_NEWLINE_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdW4iOiJjY2FpIn0.c2lnbmF0dXJl\n"


def test_trailing_newline_token_is_refused_without_echoing_it():
    """
        A jwt_token with a trailing newline (which requests would reject
        with an InvalidHeader quoting the value) fails validation, and
        apply, naming the rule but never the value.
    """
    provisioner, _, api, session = make_sunk_world(
        settings=make_sunk_settings(jwt_token=_NEWLINE_TOKEN),
        seed_jwt_key=False)
    for verb in (provisioner.validate, lambda: provisioner.apply(
            aspects=_fast())):
        with testbase.raises(CwValidationError) as caught:
            verb()
        message = str(caught.exception)
        assert "jwt_token must be a compact JWT" in message
        assert _NEWLINE_TOKEN.strip() not in message
    assert api.calls == []
    assert session.calls == []
    return


def test_slurm_client_refuses_a_malformed_token():
    """
        SlurmRestClient refuses a token that is not a compact JWT before
        sending anything, without the value in the message.
    """
    session = FakeSlurmSession()
    with testbase.raises(CwSlurmSubmitError) as caught:
        SlurmRestClient(base_url=RESTD_URL, api_version="v0.0.44",
                        user="ccai", token=_NEWLINE_TOKEN, session=session)
    assert _NEWLINE_TOKEN.strip() not in str(caught.exception)
    assert session.calls == []
    return


def test_requests_exception_text_never_reaches_the_error():
    """
        A requests exception whose text quotes the token (InvalidHeader
        repr()s header values) is reported by class name, method and path.
    """
    token = _NEWLINE_TOKEN.strip()
    session = FakeSlurmSession()
    session.raise_on["POST"] = requests.exceptions.InvalidHeader(
        "Invalid leading whitespace, reserved character(s), or return "
        "character(s) in header value: {!r}".format(token + "\n"))
    provisioner, _, _, _ = make_sunk_world(
        settings=make_sunk_settings(jwt_token=token), session=session)
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast())
    message = str(caught.exception)
    assert "InvalidHeader on POST /slurm/v0.0.44/job/submit" in message
    assert token not in message
    assert caught.exception.__context__ is None
    return


def test_reapply_after_min_job_age_does_not_resubmit():
    """
        After slurmctld forgot the finished job (MinJobAge), a re-apply
        finds it in the run's job record and submits nothing.
    """
    provisioner, _, _, session = make_sunk_world()
    provisioner.apply(aspects=_fast())
    session.jobs.clear()

    result = provisioner.apply(aspects=_fast())
    assert len(session.posts()) == 1
    job = result.created[-1]
    assert job.attributes["job_id"] == 4100
    assert job.attributes["submitted"] is False
    assert job.attributes["listed_by_slurmctld"] is False
    assert job.attributes["job_state"] == []

    plan = provisioner.plan(aspects=_fast())
    jobs = [a for a in plan.actions if a.resource_kind == "SlurmJob"]
    assert [a.intent for a in jobs] == [PlannedActionIntent.SKIP.value]
    return


def test_partial_failure_keeps_the_record_of_submitted_jobs():
    """
        With two jobs, a failure submitting the second leaves the first
        recorded, so the next apply submits only the second.
    """
    session = FakeSlurmSession()
    jobs = [make_gpu_job(name="first"), make_gpu_job(name="second")]
    provisioner, _, api, _ = make_sunk_world(jobs=jobs, session=session)

    original = session.request
    state = {"posts": 0}

    def _second_fails(method, url, **kwargs):
        if method == "POST":
            state["posts"] = state["posts"] + 1
            if state["posts"] == 2:
                return FakeResponse(status_code=500, payload={})
        return original(method, url, **kwargs)

    session.request = _second_fails
    with testbase.raises(CwSlurmSubmitError):
        provisioner.apply(aspects=_fast())
    record = json.loads(api.objects[_RECORD_PATH]["data"]["jobs.json"])
    assert record["jobs"] == {"first": 4100}

    session.request = original
    session.jobs.clear()
    result = provisioner.apply(aspects=_fast())
    submitted = {r.name: r.attributes["submitted"] for r in result.created
                 if r.kind == "SlurmJob"}
    assert submitted == {"first": False, "second": True}
    return


def test_record_write_failure_names_the_submitted_job():
    """
        When the record cannot be written after a submission the error
        names the job and its Slurm id.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.fail_methods["POST"] = 1
    with testbase.raises(CwSlurmSubmitError) as caught:
        provisioner.apply(aspects=_fast())
    assert "trainer (Slurm job id 4100)" in str(caught.exception)
    return


def test_foreign_job_record_blocks_submission_before_the_wait():
    """
        A ConfigMap of the record's name not labelled for the run is a
        conflict raised before the readiness wait; nothing is submitted.
    """
    provisioner, _, api, session = make_sunk_world()
    api.seed(path=_RECORD_PATH, obj={
        "metadata": {"name": "ccai-slurm-ccai-slurm-jobs",
                     "namespace": "default", "labels": {}},
        "data": {"jobs.json": "{}"}})
    api.ready_after = None
    with testbase.raises(CwConflictError):
        provisioner.apply(aspects=_fast(completion_timeout=60.0))
    assert session.calls == []
    return


def test_plan_on_a_cluster_not_ready_reports_pending_jobs():
    """
        plan against the run's not-yet-Ready SunkCluster reports the jobs
        as CREATE without reading the signing key or calling slurmrestd.
    """
    provisioner, _, api, session = make_sunk_world(seed_jwt_key=False)
    api.seed_sunk_cluster(namespace="default", name="ccai-slurm",
                          labels={RUN_ID_LABEL: "run-0001"})
    api.ready_after = None
    plan = provisioner.plan(aspects=_fast())
    intents = {(a.resource_kind, a.resource_name): a.intent
               for a in plan.actions}
    assert intents[("SunkCluster", "ccai-slurm")] == \
        PlannedActionIntent.SKIP.value
    assert intents[("SlurmJob", "trainer")] == \
        PlannedActionIntent.CREATE.value
    assert session.calls == []
    assert api.methods(method="GET", contains="jwt-secret") == []
    return


def test_plan_reports_foreign_objects_as_conflicts():
    """
        plan raises the same CwConflictError apply would for a foreign
        same-named SunkCluster or SCIM Secret, and never reads the foreign
        cluster's signing key.
    """
    provisioner, _, api, session = make_sunk_world()
    api.seed_sunk_cluster(namespace="default", name="ccai-slurm",
                          labels={RUN_ID_LABEL: "another-run"})
    with testbase.raises(CwConflictError):
        provisioner.plan(aspects=_fast())
    assert api.methods(method="GET", contains="jwt-secret") == []
    assert session.calls == []

    provisioner, _, api, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    api.seed_secret(namespace="default",
                    name="ccai-slurm-nsscache-scim-secret",
                    data={"nsscache-scim-auth-token": b"operator-owned"})
    with testbase.raises(CwConflictError):
        provisioner.plan(aspects=_fast())
    return


def test_readiness_keeps_waiting_while_validation_is_in_progress():
    """
        ValidationSucceeded=False without reason Error is waited on (it
        may still reconcile) until the timeout, not failed at once.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.status_override = {"conditions": [
        {"type": "Ready", "status": "False", "reason": "Bootstrapping"},
        {"type": "ValidationSucceeded", "status": "False",
         "reason": "InProgress", "message": "checking"}]}
    with testbase.raises(CwSunkTimeoutError) as caught:
        provisioner.apply(aspects=_fast(completion_timeout=0.05,
                                        completion_interval=0.01))
    assert "ValidationSucceeded (InProgress): checking" in \
        str(caught.exception)
    return


def _confirming(**overrides: Any) -> AspectsKubernetes:
    """
        Fast AspectsKubernetes that also confirms destroy.
    """
    aspects = _fast(**overrides)
    aspects.confirm = True
    return aspects


def test_destroy_waits_for_the_sunk_cluster_to_be_gone():
    """
        destroy polls the deleted SunkCluster until 404 before it removes
        the namespace.
    """
    provisioner, kube, api, _ = make_sunk_world()
    provisioner.apply(aspects=_fast())
    api.finalize_gets = 2

    provisioner.destroy(aspects=_confirming())
    assert _CLUSTER_PATH not in api.objects
    assert len(api.methods(method="GET", contains="/sunkclusters/")) >= 3
    assert len(kube._store) == 0
    return


def test_destroy_timeout_is_a_sweep_failure_and_keeps_the_namespace():
    """
        A SunkCluster still there after completion_timeout is a destroy
        sweep failure; the record and Secret are still removed and the
        namespace stays.
    """
    provisioner, kube, api, _ = make_sunk_world(
        settings=make_sunk_settings(scim_token=SCIM_TOKEN))
    provisioner.apply(aspects=_fast())
    api.finalize_gets = -1

    with testbase.raises(ProvisioningDestroyError) as caught:
        provisioner.destroy(aspects=_confirming(completion_timeout=0.05,
                                                completion_interval=0.01))
    assert "sunkcluster default/ccai-slurm" in str(caught.exception)
    assert _RECORD_PATH not in api.objects
    assert _SCIM_PATH not in api.objects
    assert len(kube._store) == 1
    return


def test_deleting_sunk_clusters_do_not_count_as_active():
    """
        Another SunkCluster that is being deleted does not block apply.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.seed_sunk_cluster(namespace="tenant-slurm", name="old",
                          deleting_for=-1)
    provisioner.apply(aspects=_fast())
    assert _CLUSTER_PATH in api.objects
    return


def test_apply_right_after_destroy_waits_out_the_old_cluster():
    """
        apply finds the run's SunkCluster still being deleted, waits until
        it is gone and creates a new one.
    """
    provisioner, _, api, _ = make_sunk_world()
    api.seed_sunk_cluster(namespace="default", name="ccai-slurm",
                          labels={RUN_ID_LABEL: "run-0001"}, deleting_for=2)
    provisioner.apply(aspects=_fast())
    created = api.objects[_CLUSTER_PATH]
    assert "deletionTimestamp" not in created["metadata"]
    assert len(api.methods(method="POST", contains="/sunkclusters")) == 1
    return


class _LegacyObject:
    """
        A typed-spec stand-in for an object a pre-1.8.0 release applied.
    """

    def __init__(self, *, name: str, labels: Dict[str, str]) -> None:
        self.name = name
        self.labels = dict(labels)
        return


def test_destroy_with_settings_removes_legacy_objects_of_the_run():
    """
        Upgrade path (D81): destroy of a spec with SunkSettings also deletes
        the sunk-* objects an older release applied for the run, and keeps
        those of another run.
    """
    provisioner, kube, _, _ = make_sunk_world()
    kube.statefulsets.apply(spec=_LegacyObject(
        name="sunk-mysql", labels={RUN_ID_LABEL: "run-0001"}),
        namespace="default")
    kube.daemonsets.apply(spec=_LegacyObject(
        name="sunk-slurmd", labels={RUN_ID_LABEL: "another-run"}),
        namespace="default")

    provisioner.destroy(aspects=_confirming())

    with testbase.raises(KeyError):
        kube.statefulsets.get(name="sunk-mysql", namespace="default")
    assert kube.daemonsets.get(name="sunk-slurmd",
                               namespace="default").name == "sunk-slurmd"
    return
