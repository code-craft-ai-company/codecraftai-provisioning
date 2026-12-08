"""
    .. module:: sunkfakes
        :platform: Darwin, Linux, Unix, Windows
        :synopsis: Fakes for the SUNK Self-Service tests: an in-memory
                   Kubernetes REST client (SunkCluster custom resources and
                   Secrets) and a scripted slurmrestd session.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import copy
import json
import logging

from typing import Any, Dict, List, Optional

import requests

from ccai.restclient.kubernetes.kubernetesapierror import (
    KubernetesApiRequestError
)

from ccai.provisioning.venues.coreweave.coreweaveworkloadprovisioner import (
    CoreweaveWorkloadProvisioner
)
from ccai.provisioning.venues.coreweave.coreweaveworkloadspec import (
    CoreweaveWorkloadSpec
)
from ccai.provisioning.venues.coreweave.cwsunksettings import (
    SunkNodeGroup, SunkSettings
)

from ccai.tests.provisioning.venues.coreweave.testsupport import (
    MockCoreweaveClient, MockKubernetesClient, make_gpu_job, make_slurm_venue
)


SUNK_PREFIX = "/apis/sunk.coreweave.com/v1alpha1"

SCIM_TOKEN = "scim-SECRET-token-value-0123456789"
JWT_SIGNING_KEY = b"jwt-signing-KEY-material-0123456789abcdef"
CALLER_JWT = "eyJ.caller-SECRET-jwt.sig"
RESTD_URL = "https://slurm-rest.example.test"


class FakeKubeApi:
    """
        An in-memory API server for the SunkCluster and Secret paths.

        ``ready_after`` is the number of GETs of a SunkCluster after which
        its ``Ready`` condition turns ``True`` (``None`` keeps it pending).
        ``status_override`` replaces the status the fake reports.
        ``finalize_gets``: when set, a DELETE only marks the object with a
        ``deletionTimestamp`` and it disappears after that many further
        GETs (``-1`` never), as an object with finalizers does.
    """

    def __init__(self) -> None:
        self.objects: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.ready_after: Optional[int] = 1
        self.status_override: Optional[Dict[str, Any]] = None
        self.crd_missing = False
        self.finalize_gets: Optional[int] = None
        self.fail_methods: Dict[str, int] = {}
        self._finalizing: Dict[str, int] = {}
        self._version = 0
        self._gets: Dict[str, int] = {}
        return

    # ---------------------------------------------------------- helpers

    def seed(self, *, path: str, obj: Dict[str, Any]) -> None:
        self.objects[path] = copy.deepcopy(obj)
        return

    def seed_secret(self, *, namespace: str, name: str,
                    data: Dict[str, bytes],
                    labels: Optional[Dict[str, str]] = None) -> None:
        encoded = {key: base64.b64encode(value).decode("ascii")
                   for key, value in data.items()}
        self.seed(path="/api/v1/namespaces/{}/secrets/{}".format(namespace,
                                                                 name),
                  obj={"metadata": {"name": name, "namespace": namespace,
                                    "labels": dict(labels or {})},
                       "data": encoded})
        return

    def seed_sunk_cluster(self, *, namespace: str, name: str,
                          labels: Optional[Dict[str, str]] = None,
                          deleting_for: Optional[int] = None) -> None:
        path = "{}/namespaces/{}/sunkclusters/{}".format(SUNK_PREFIX,
                                                        namespace, name)
        metadata: Dict[str, Any] = {"name": name, "namespace": namespace,
                                    "labels": dict(labels or {})}
        if deleting_for is not None:
            metadata["deletionTimestamp"] = "2026-12-07T00:00:00Z"
            self._finalizing[path] = deleting_for
        self.seed(path=path,
                  obj={"apiVersion": "sunk.coreweave.com/v1alpha1",
                       "kind": "SunkCluster", "metadata": metadata,
                       "spec": {}})
        return

    def _next_version(self) -> str:
        self._version = self._version + 1
        return str(self._version)

    def methods(self, *, method: str, contains: str = "") -> List[str]:
        return [c["path"] for c in self.calls
                if c["method"] == method and contains in c["path"]]

    @staticmethod
    def _error(status: int, method: str, path: str) -> None:
        raise KubernetesApiRequestError(
            "The Kubernetes API request failed.\nMETHOD: {}\nPATH: {}\n"
            "STATUS: {}".format(method, path, status), status=status,
            reason="NotFound" if status == 404 else "AlreadyExists")

    def _status(self, path: str) -> Dict[str, Any]:
        if self.status_override is not None:
            return copy.deepcopy(self.status_override)
        count = self._gets.get(path, 0)
        ready = self.ready_after is not None and count >= self.ready_after
        if ready is True:
            return {"conditions": [
                {"type": "Ready", "status": "True", "reason": "Ready",
                 "message": ""},
                {"type": "ValidationSucceeded", "status": "True",
                 "reason": "Ready", "message": ""}]}
        return {"conditions": [
            {"type": "Ready", "status": "False", "reason": "Bootstrapping",
             "message": "Waiting for conditions: NodePoolsAvailable"},
            {"type": "NodePoolsAvailable", "status": "False",
             "reason": "InProgress",
             "message": "NodePools not at target: [gpu]"},
            {"type": "ValidationSucceeded", "status": "True",
             "reason": "Ready", "message": ""}]}

    # ------------------------------------------------------- transport

    def request(self, *, method: str, path: str,
                params: Optional[Dict[str, Any]] = None,
                body: Optional[Dict[str, Any]] = None,
                content_type: Optional[str] = None,
                timeout_seconds: Optional[float] = None) -> Any:
        self.calls.append({"method": method, "path": path,
                           "params": copy.deepcopy(params),
                           "body": copy.deepcopy(body),
                           "timeout_seconds": timeout_seconds})

        if self.crd_missing is True and path.startswith(SUNK_PREFIX):
            self._error(404, method, path)

        if self.fail_methods.get(method, 0) > 0 and "/configmaps" in path:
            self.fail_methods[method] = self.fail_methods[method] - 1
            raise KubernetesApiRequestError("injected failure", status=500,
                                            reason="InternalError")

        if method == "GET" and path in self._finalizing:
            remaining = self._finalizing[path]
            if remaining == 0:
                del self._finalizing[path]
                del self.objects[path]
            elif remaining > 0:
                self._finalizing[path] = remaining - 1

        if method == "GET" and path in self.objects:
            obj = copy.deepcopy(self.objects[path])
            if "/sunkclusters/" in path:
                self._gets[path] = self._gets.get(path, 0) + 1
                obj["status"] = self._status(path)
            return obj

        if method == "GET" and path.endswith("/sunkclusters"):
            selector = (params or {}).get("labelSelector", None)
            items = []
            cluster_wide = "/namespaces/" not in path
            for key, obj in sorted(self.objects.items()):
                if "/sunkclusters/" not in key:
                    continue
                if cluster_wide is False and not key.startswith(path + "/"):
                    continue
                if selector is not None:
                    label, _, value = selector.partition("=")
                    labels = obj["metadata"].get("labels", {})
                    if labels.get(label, None) != value:
                        continue
                listed = copy.deepcopy(obj)
                listed["status"] = self._status(key)
                items.append(listed)
            return {"items": items}

        if method == "GET":
            self._error(404, method, path)

        if method == "POST":
            name = body["metadata"]["name"]
            item_path = "{}/{}".format(path, name)
            if item_path in self.objects:
                self._error(409, method, path)
            stored = copy.deepcopy(body)
            stored["metadata"]["resourceVersion"] = self._next_version()
            self.objects[item_path] = stored
            return copy.deepcopy(stored)

        if method == "PUT":
            if path not in self.objects:
                self._error(404, method, path)
            current = self.objects[path]["metadata"].get("resourceVersion")
            sent = body["metadata"].get("resourceVersion", None)
            if sent is not None and sent != current:
                self._error(409, method, path)
            stored = copy.deepcopy(body)
            stored["metadata"]["resourceVersion"] = self._next_version()
            self.objects[path] = stored
            return copy.deepcopy(stored)

        if method == "DELETE":
            if path not in self.objects:
                self._error(404, method, path)
            if self.finalize_gets is not None and "/sunkclusters/" in path:
                self.objects[path]["metadata"]["deletionTimestamp"] = \
                    "2026-12-07T00:00:00Z"
                self._finalizing[path] = self.finalize_gets
                return {}
            del self.objects[path]
            return {}

        raise AssertionError("unexpected request {} {}".format(method, path))


class FakeResponse:
    """
        A ``requests.Response`` stand-in.
    """

    def __init__(self, *, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        return

    def json(self) -> Any:
        return copy.deepcopy(self._payload)


class FakeSlurmSession:
    """
        A scripted slurmrestd: records every request and keeps the
        submitted jobs. ``submit_response`` overrides the submit answer;
        ``raise_on`` makes a method raise a ``requests`` exception.
    """

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.jobs: List[Dict[str, Any]] = []
        self.next_job_id = 4100
        self.submit_response: Optional[FakeResponse] = None
        self.raise_on: Dict[str, Exception] = {}
        return

    def request(self, method: str, url: str, json: Any = None,
                headers: Optional[Dict[str, str]] = None,
                timeout: Any = None) -> FakeResponse:
        self.calls.append({"method": method, "url": url,
                           "json": copy.deepcopy(json),
                           "headers": dict(headers or {}),
                           "timeout": timeout})
        if method in self.raise_on:
            raise self.raise_on[method]

        if method == "POST" and url.endswith("/job/submit"):
            if self.submit_response is not None:
                return self.submit_response
            job_id = self.next_job_id
            self.next_job_id = self.next_job_id + 1
            self.jobs.append({"job_id": job_id, "name": json["job"]["name"],
                              "comment": {"job": json["job"]["comment"]},
                              "job_state": ["PENDING"],
                              "user_name": headers["X-SLURM-USER-NAME"]})
            return FakeResponse(status_code=200,
                                payload={"job_id": job_id,
                                         "step_id": "batch", "errors": [],
                                         "warnings": []})

        if method == "GET" and url.endswith("/jobs/"):
            return FakeResponse(status_code=200,
                                payload={"jobs": copy.deepcopy(self.jobs),
                                         "errors": []})

        if method == "GET" and "/job/" in url:
            job_id = int(url.rsplit("/", 1)[1])
            found = [j for j in self.jobs if j["job_id"] == job_id]
            return FakeResponse(status_code=200,
                                payload={"jobs": copy.deepcopy(found),
                                         "errors": []})

        raise AssertionError("unexpected slurmrestd call {} {}".format(method,
                                                                     url))

    def posts(self) -> List[Dict[str, Any]]:
        return [c for c in self.calls if c["method"] == "POST"]


class CapturedLogs(logging.Handler):
    """
        Collects every formatted log record of every logger while active.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: List[str] = []
        self._previous = None
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())
        return

    def __enter__(self) -> "CapturedLogs":
        root = logging.getLogger()
        self._previous = root.level
        root.addHandler(self)
        root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: Any) -> None:
        root = logging.getLogger()
        root.removeHandler(self)
        root.setLevel(self._previous)
        return

    def text(self) -> str:
        return "\n".join(self.lines)


def make_sunk_settings(**overrides: Any) -> SunkSettings:
    """
        Build valid :class:`SunkSettings`.
    """
    values: Dict[str, Any] = {
        "cluster_name": "ccai-slurm",
        "nodes": [SunkNodeGroup(name="control-plane",
                                instance_type="cd-gp-a192-genoa", count=2,
                                control_plane=True),
                  SunkNodeGroup(name="gpu", instance_type="gd-8xh100ib-i128",
                                count=4)],
        "login_groups": ["slurm-users"],
        "restd_url": RESTD_URL,
        "slurm_user": "ccai",
    }
    values.update(overrides)
    rtnval = SunkSettings(**values)
    return rtnval


def make_sunk_spec(*, settings: Optional[SunkSettings] = None, jobs=None,
                   services=None,
                   namespace: str = "default") -> CoreweaveWorkloadSpec:
    """
        Build a ``sub_mode='sunk'`` spec with settings.
    """
    if settings is None:
        settings = make_sunk_settings()
    if jobs is None:
        jobs = [make_gpu_job()]
    rtnval = CoreweaveWorkloadSpec(run_id="run-0001", cluster_id="cluster-1",
                                   namespace=namespace, jobs=jobs,
                                   services=services, sub_mode="sunk",
                                   sunk=settings)
    return rtnval


def make_sunk_world(*, settings: Optional[SunkSettings] = None, jobs=None,
                    seed_jwt_key: bool = True,
                    session: Optional[FakeSlurmSession] = None) -> Any:
    """
        Build a provisioner over a mock cluster with a fake REST client and
        a fake slurmrestd. Returns ``(provisioner, kube, api, session)``.
    """
    kube = MockKubernetesClient()
    api = FakeKubeApi()
    kube.api_client = api
    if session is None:
        session = FakeSlurmSession()
    spec = make_sunk_spec(settings=settings, jobs=jobs)
    if seed_jwt_key is True:
        # The operator-generated JWT signing-key Secret (not the run's).
        api.seed_secret(namespace="default",
                        name=spec.sunk.effective_jwt_secret_name,
                        data={"jwt.key": JWT_SIGNING_KEY})
    provisioner = CoreweaveWorkloadProvisioner(
        venue=make_slurm_venue(), coreweave_client=MockCoreweaveClient(),
        spec=spec, kubernetes_client=kube, slurm_rest_session=session)
    rtnval = (provisioner, kube, api, session)
    return rtnval


def connection_error() -> Exception:
    """
        A ``requests`` connection failure carrying a prepared request whose
        headers hold the token (as a real one would).
    """
    request = requests.Request("POST", RESTD_URL + "/x",
                               headers={"X-SLURM-USER-TOKEN": CALLER_JWT})
    rtnval = requests.ConnectionError("connection refused",
                                      request=request.prepare())
    return rtnval


__all__ = ["CALLER_JWT", "CapturedLogs", "FakeKubeApi", "FakeResponse",
           "FakeSlurmSession", "JWT_SIGNING_KEY", "RESTD_URL", "SCIM_TOKEN",
           "SUNK_PREFIX", "connection_error", "make_sunk_settings",
           "make_sunk_spec", "make_sunk_world"]
