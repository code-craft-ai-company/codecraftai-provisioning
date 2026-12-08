"""
    .. module:: cwsunkrenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: CwSunkRenderer — renders the SUNK (Slurm on Kubernetes)
        resources of the optional CoreWeave Slurm sub-mode: the SUNK
        Self-Service ``SunkCluster`` custom resource, the run's SCIM token
        Secret and the slurmrestd job submissions.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib
import json
import shlex

from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.coreweave.cwsunksettings import SunkSettings


RUN_ID_LABEL = "codecraftai-run-id"

# SunkCluster reference, "Resource definition"
# (https://docs.coreweave.com/products/sunk/reference/sunkcluster-reference).
SUNK_API_GROUP = "sunk.coreweave.com"
SUNK_API_VERSION = "v1alpha1"
SUNK_CLUSTER_KIND = "SunkCluster"
SUNK_CLUSTER_PLURAL = "sunkclusters"

# Create a SUNK Self-Service cluster, prerequisites: "Name the Secret
# [CLUSTER-NAME]-nsscache-scim-secret ... store the token under the key
# nsscache-scim-auth-token."
SCIM_SECRET_SUFFIX = "-nsscache-scim-secret"
SCIM_SECRET_KEY = "nsscache-scim-auth-token"

# The marker put in a submitted job's ``comment`` so a re-apply finds the
# run's jobs instead of submitting them twice.
SLURM_JOB_COMMENT_PREFIX = "codecraftai-run-id="

_DEFAULT_JOB_PATH = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_DEFAULT_WORKING_DIRECTORY = "/tmp"


def scim_secret_name(*, cluster_name: str) -> str:
    """
        The name SUNK Self-Service reads the SCIM token Secret from.

        :param cluster_name: The SunkCluster name.

        :returns: ``<cluster_name>-nsscache-scim-secret``.
    """
    rtnval = "{}{}".format(cluster_name, SCIM_SECRET_SUFFIX)
    return rtnval


def pyxis_image_reference(image: str) -> str:
    """
        Translate a container image reference to the form Pyxis'
        ``--container-image`` takes.

        Pyxis takes ``[USER@][REGISTRY#]IMAGE[:TAG]|PATH``
        (https://github.com/NVIDIA/pyxis, ``--container-image``): the
        registry is separated by ``#``, not ``/``. The first path component
        is a registry when it holds a ``.`` or ``:`` or is ``localhost``
        (the Docker reference rule); a path (``/...sqsh``) passes through.

        :param image: A Docker-style reference or an absolute path.

        :returns: The Pyxis reference.
    """
    if image.startswith("/"):
        rtnval = image
        return rtnval

    first, sep, rest = image.partition("/")
    if sep == "/" and ("." in first or ":" in first or first == "localhost"):
        rtnval = "{}#{}".format(first, rest)
        return rtnval

    rtnval = image
    return rtnval


class CwSunkRenderer:
    """
        Renders the SUNK resources of ``sub_mode='sunk'``.

        :meth:`render_sunk_cluster`, :meth:`render_scim_secret` and
        :meth:`render_job_submission` are the live path (SUNK Self-Service,
        https://docs.coreweave.com/products/sunk/about-self-service-sunk):
        provisioning applies one ``SunkCluster`` and CoreWeave's operators
        create the Slurm control plane, the accounting database
        (``CWDBCluster``) and its credentials, the munge key and the JWT
        signing key. No database password is rendered: in SUNK 8.x the
        operator derives the database credentials itself (slurm parameter
        reference, ``accounting.database.existingSecret``: "For moco/cwdb:
        auto-derived if not set"), and Self-Service exposes no field for
        one.

        LEGACY, kept only because released tests pin it (D25):
        :meth:`render` / :meth:`bundle_hash` emit the pre-D80 made-up bundle
        described below. It is not SUNK (the SUNK documentation defines no
        ``sunk-slurmctld``/``sunk-slurmd``/``sunk-mysql`` objects; the
        operators create the control plane) and the provisioner never
        applies it.

        The legacy bundle: a "slurmctld" Deployment, a ``slurmd`` DaemonSet
        and a MySQL StatefulSet with no root-password setting, a
        deterministic function of ``(workload_names, run_id, namespace)``.
        :meth:`render` feeds the dormant ``_apply_sunk`` and the
        ownership-checked legacy destroy; neither the plan nor the apply of
        a spec with :class:`SunkSettings` uses it, and a spec without
        settings is refused at validate and apply.
    """

    SLURM_CONTROLLER_IMAGE = "ghcr.io/coreweave/sunk-slurmctld:stable"
    SLURMD_IMAGE = "ghcr.io/coreweave/sunk-slurmd:stable"
    MYSQL_IMAGE = "mysql:8.0"

    def render(self, *, namespace: str, run_id: str,
               workload_names: List[str]) -> List[Dict[str, Any]]:
        """
            Render the full Sunk manifest bundle.

            :param namespace: The target Kubernetes namespace.
            :param run_id: The ccai run identifier (label value).
            :param workload_names: The names of the Slurm workloads being
                placed (recorded as a controller annotation so the bundle
                is content-distinct per declared workload set).

            :returns: An ordered list of manifest dicts —
                ``[mysql StatefulSet, slurm controller Deployment,
                slurmd DaemonSet]``.
        """
        base_labels = {RUN_ID_LABEL: run_id}

        ordered_names = sorted(workload_names)

        mysql = self._render_mysql(namespace=namespace, labels=base_labels)
        controller = self._render_controller(namespace=namespace,
                                             labels=base_labels,
                                             workload_names=ordered_names)
        slurmd = self._render_slurmd(namespace=namespace, labels=base_labels)

        rtnval = [mysql, controller, slurmd]
        return rtnval

    def bundle_hash(self, *, namespace: str, run_id: str,
                    workload_names: List[str]) -> str:
        """
            Return a deterministic content hash of the rendered bundle.

            :param namespace: The target Kubernetes namespace.
            :param run_id: The ccai run identifier.
            :param workload_names: The Slurm workload names.

            :returns: A hex SHA-256 digest of the canonicalised bundle.
        """
        bundle = self.render(namespace=namespace, run_id=run_id,
                             workload_names=workload_names)
        canonical = json.dumps(bundle, sort_keys=True, separators=(",", ":"))

        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        rtnval = digest
        return rtnval

    def _render_mysql(self, *, namespace: str,
                      labels: Dict[str, str]) -> Dict[str, Any]:
        """
            Render the Sunk accounting MySQL StatefulSet.

            :param namespace: The target namespace.
            :param labels: The base label map.

            :returns: A StatefulSet manifest dict.
        """
        component_labels = dict(labels)
        component_labels["app"] = "sunk-mysql"

        manifest: Dict[str, Any] = {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {"name": "sunk-mysql", "namespace": namespace,
                         "labels": component_labels},
            "spec": {
                "serviceName": "sunk-mysql",
                "replicas": 1,
                "selector": {"matchLabels": component_labels},
                "template": {
                    "metadata": {"labels": component_labels},
                    "spec": {"containers": [
                        {"name": "mysql", "image": self.MYSQL_IMAGE}]},
                },
            },
        }
        return manifest

    def _render_controller(self, *, namespace: str, labels: Dict[str, str],
                           workload_names: List[str]) -> Dict[str, Any]:
        """
            Render the Sunk Slurm controller Deployment.

            :param namespace: The target namespace.
            :param labels: The base label map.
            :param workload_names: The Slurm workload names (annotation).

            :returns: A Deployment manifest dict.
        """
        component_labels = dict(labels)
        component_labels["app"] = "sunk-slurmctld"

        manifest: Dict[str, Any] = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "sunk-slurmctld",
                "namespace": namespace,
                "labels": component_labels,
                "annotations": {
                    "codecraftai-sunk-workloads": ",".join(workload_names),
                },
            },
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": component_labels},
                "template": {
                    "metadata": {"labels": component_labels},
                    "spec": {"containers": [
                        {"name": "slurmctld",
                         "image": self.SLURM_CONTROLLER_IMAGE}]},
                },
            },
        }
        return manifest

    def _render_slurmd(self, *, namespace: str,
                       labels: Dict[str, str]) -> Dict[str, Any]:
        """
            Render the Sunk ``slurmd`` DaemonSet.

            :param namespace: The target namespace.
            :param labels: The base label map.

            :returns: A DaemonSet manifest dict.
        """
        component_labels = dict(labels)
        component_labels["app"] = "sunk-slurmd"

        manifest: Dict[str, Any] = {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": "sunk-slurmd", "namespace": namespace,
                         "labels": component_labels},
            "spec": {
                "selector": {"matchLabels": component_labels},
                "template": {
                    "metadata": {"labels": component_labels},
                    "spec": {"containers": [
                        {"name": "slurmd", "image": self.SLURMD_IMAGE}]},
                },
            },
        }
        return manifest


    # ------------------------------------------------------------------
    # SUNK Self-Service (live path)
    # ------------------------------------------------------------------

    def render_sunk_cluster(self, *, settings: SunkSettings, namespace: str,
                            run_id: str) -> Dict[str, Any]:
        """
            Render the ``SunkCluster`` custom resource.

            Fields follow the SunkCluster reference: ``spec.nodes``
            (NodeSpec), ``spec.login.groups`` (LoginGroup, documented
            defaults left implicit), ``spec.sunkVersion`` /
            ``spec.slurmVersion`` / ``spec.slurmConfig`` only when set, and
            ``spec.features.restd.enabled: true`` because the jobs are
            submitted through slurmrestd (the feature is off by default).
            The run-id label lets destroy and inventory find it.

            :param settings: The :class:`SunkSettings`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.

            :returns: The manifest dict (holds no secret).
        """
        spec: Dict[str, Any] = {
            "nodes": [group.to_manifest() for group in settings.nodes],
            "features": {"restd": {"enabled": True}},
        }
        if settings.sunk_version is not None:
            spec["sunkVersion"] = settings.sunk_version
        if settings.slurm_version is not None:
            spec["slurmVersion"] = settings.slurm_version
        if len(settings.slurm_config) > 0:
            spec["slurmConfig"] = dict(sorted(settings.slurm_config.items()))
        if len(settings.login_groups) > 0:
            spec["login"] = {"groups": [{"name": group}
                                        for group in settings.login_groups]}

        rtnval: Dict[str, Any] = {
            "apiVersion": "{}/{}".format(SUNK_API_GROUP, SUNK_API_VERSION),
            "kind": SUNK_CLUSTER_KIND,
            "metadata": {"name": settings.cluster_name,
                         "namespace": namespace,
                         "labels": {RUN_ID_LABEL: run_id}},
            "spec": spec,
        }
        return rtnval

    def render_scim_secret(self, *, settings: SunkSettings, namespace: str,
                           run_id: str) -> Optional[Dict[str, Any]]:
        """
            Render the SCIM token Secret, or ``None`` without a token.

            The returned manifest HOLDS THE TOKEN (base64, which is not
            encryption): hand it to the API call and drop it; never log it.

            :param settings: The :class:`SunkSettings`.
            :param namespace: The target namespace.
            :param run_id: The ccai run identifier.

            :returns: A ``v1`` Secret manifest, or ``None``.
        """
        token = settings.scim_token
        if token is None:
            rtnval = None
            return rtnval

        encoded = base64.b64encode(token.encode("utf-8")).decode("ascii")
        rtnval = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": scim_secret_name(cluster_name=settings.cluster_name),
                "namespace": namespace,
                "labels": {RUN_ID_LABEL: run_id},
            },
            "data": {SCIM_SECRET_KEY: encoded},
        }
        return rtnval

    def render_job_submission(self, *, job: Any, settings: SunkSettings,
                              run_id: str) -> Dict[str, Any]:
        """
            Render the slurmrestd ``POST /slurm/<ver>/job/submit`` body for
            one :class:`WorkloadJob`.

            Body shape per the Slurm REST API reference
            (https://slurm.schedmd.com/rest_api.html, ``job_submit_req``:
            ``script`` plus ``job`` = ``job_desc_msg``; SchedMD's example in
            https://slurm.schedmd.com/rest.html submits the same shape):

            - ``script``: a bash batch script that runs the job's command in
              its image with Pyxis (``srun --container-image``; Pyxis and
              Enroot are available in both SUNK modes, choose-operation-mode
              note). slurmrestd does not read ``#SBATCH`` lines, so every
              option is a ``job`` field.
            - ``job.name``, ``job.environment`` (the job's env, plus a
              default ``PATH`` unless it sets one),
              ``job.current_working_directory`` (default ``/tmp``),
              ``job.nodes`` (the replica count), ``job.tres_per_node``
              (``gres/gpu=<count>`` for a GPU accelerator; SUNK sets
              ``GresTypes: gpu``), optional ``partition`` / ``account``,
              and ``job.comment`` carrying the run-id marker.

            :param job: The :class:`WorkloadJob`.
            :param settings: The :class:`SunkSettings`.
            :param run_id: The ccai run identifier.

            :returns: The request body dict.
        """
        command = [str(arg) for arg in (job.command or [])]
        image_arg = "--container-image={}".format(
            pyxis_image_reference(job.image))
        script_lines = ["#!/bin/bash",
                        "set -euo pipefail",
                        shlex.join(["srun", image_arg] + command)]
        # The script runs on Linux: "\n" whatever the provisioning host is.
        script = "\n".join(script_lines) + "\n"

        environment: List[str] = []
        env = job.env or {}
        for key in sorted(env.keys()):
            environment.append("{}={}".format(key, env[key]))
        if "PATH" not in env:
            environment.append(_DEFAULT_JOB_PATH)

        working_directory = settings.job_working_directory
        if working_directory is None:
            working_directory = _DEFAULT_WORKING_DIRECTORY

        job_desc: Dict[str, Any] = {
            "name": job.name,
            "environment": environment,
            "current_working_directory": working_directory,
            "nodes": str(job.replicas),
            "comment": "{}{}".format(SLURM_JOB_COMMENT_PREFIX, run_id),
        }

        gpus = 0
        for accel in (job.accelerators or []):
            if str(getattr(accel, "kind", "")).upper() == "GPU":
                gpus = gpus + int(getattr(accel, "count", 0) or 0)
        if gpus > 0:
            job_desc["tres_per_node"] = "gres/gpu={}".format(gpus)

        if settings.job_partition is not None:
            job_desc["partition"] = settings.job_partition
        if settings.job_account is not None:
            job_desc["account"] = settings.job_account

        rtnval = {"script": script, "job": job_desc}
        return rtnval


__all__ = ["CwSunkRenderer", "RUN_ID_LABEL", "SCIM_SECRET_KEY",
           "SLURM_JOB_COMMENT_PREFIX", "SUNK_API_GROUP", "SUNK_API_VERSION",
           "SUNK_CLUSTER_KIND", "SUNK_CLUSTER_PLURAL", "pyxis_image_reference",
           "scim_secret_name"]
