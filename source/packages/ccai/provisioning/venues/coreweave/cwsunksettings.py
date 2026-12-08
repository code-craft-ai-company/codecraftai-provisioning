"""
    .. module:: cwsunksettings
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: SunkSettings and SunkNodeGroup — the SUNK Self-Service
        cluster and Slurm REST settings of a ``sub_mode='sunk'`` CoreWeave
        workload spec.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The field names and rules follow the public SunkCluster reference,
    https://docs.coreweave.com/products/sunk/reference/sunkcluster-reference
    (``spec.nodes``, ``spec.login.groups``, ``spec.slurmConfig``,
    ``spec.features.restd``), and the Slurm JWT and REST documentation,
    https://slurm.schedmd.com/jwt.html and
    https://slurm.schedmd.com/rest_api.html.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import re

from typing import Dict, List, Optional
from urllib.parse import urlparse

from ccai.provisioning.venues.coreweave.cwerrors import CwValidationError


# SunkCluster reference, NodeSpec.name: "Must be 1-30 characters and match
# ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$".
_NODE_GROUP_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_NODE_GROUP_NAME_MAX = 30

# The SunkCluster name prefixes the names of the objects the operator makes
# (``<cluster>-login-<group>``, ``<cluster>-nsscache-scim-secret``). The
# docs give no limit, so the conservative choice is a DNS-1123 label.
_CLUSTER_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_CLUSTER_NAME_MAX = 40

# A Kubernetes object name (RFC 1123 subdomain); it becomes a path segment.
_SECRET_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?"
                          r"(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*\Z")

# SunkCluster reference, NodeSpec.computeClass.
_COMPUTE_CLASSES = ("default", "spot")

# A POSIX.1-2017 portable user name (the Slurm "sun" claim,
# https://slurm.schedmd.com/jwt.html "Compatibility").
_POSIX_USER = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*\Z")

# The data_parser plugin SUNK's own example pins ("-dv0.0.44", slurm
# parameter reference, ``rest.args``); Slurm 25.11 ships with SUNK 8.x
# (https://docs.coreweave.com/products/sunk/reference/sunk-slurm-versions).
DEFAULT_SLURM_REST_API_VERSION = "v0.0.44"
_REST_API_VERSION = re.compile(r"^v0\.0\.[0-9]+\Z")

# A compact JWS (RFC 7515 section 7.1), as cwslurmrest.is_compact_jwt.
_COMPACT_JWT = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")

# A short default lifetime for the JWTs minted for slurmrestd.
DEFAULT_JWT_LIFESPAN_SECONDS = 900

_SECRET_PLACEHOLDER = "***"


class SunkNodeGroup:
    """
        One ``spec.nodes`` entry of a SunkCluster: a Node Pool, plus a
        NodeSet when it is not the control plane.
    """

    def __init__(self, *, name: str, instance_type: str, count: int,
                 control_plane: bool = False,
                 compute_class: str = "default") -> None:
        """
            Construct a :class:`SunkNodeGroup`.

            :param name: Node-group name (Node Pool and NodeSet name).
            :param instance_type: CoreWeave instance ID, e.g.
                ``gd-8xh100ib-i128``.
            :param count: Number of nodes.
            :param control_plane: ``True`` when this group hosts the Slurm
                control plane.
            :param compute_class: ``default`` or ``spot``.

            :returns: ``None``.
        """
        self.name = name
        self.instance_type = instance_type
        self.count = count
        self.control_plane = control_plane
        self.compute_class = compute_class
        return

    def to_manifest(self) -> Dict[str, object]:
        """
            Render this group as a SunkCluster ``spec.nodes`` entry.

            :returns: The ``NodeSpec`` dict.
        """
        rtnval: Dict[str, object] = {"name": self.name,
                                     "instanceType": self.instance_type,
                                     "count": self.count,
                                     "controlPlane": self.control_plane}
        if self.compute_class != "default":
            rtnval["computeClass"] = self.compute_class
        return rtnval


class SunkSettings:
    """
        The SUNK settings of a ``sub_mode='sunk'`` CoreWeave workload spec.

        The venue targets SUNK Self-Service, the mode CoreWeave documents as
        recommended for a new cluster on CKS: provisioning applies one
        ``SunkCluster`` custom resource and CoreWeave's operators build the
        Slurm control plane, its accounting database and its secrets
        (https://docs.coreweave.com/products/sunk/choose-operation-mode).

        The spec's :class:`WorkloadJob` entries are submitted as Slurm batch
        jobs through ``slurmrestd`` once the cluster reports ``Ready``. That
        needs ``restd_url`` (a slurmrestd endpoint reachable from the
        provisioning host), ``slurm_user`` and a token source: either a
        caller-minted ``jwt_token`` or the cluster's JWT signing-key Secret
        (``jwt_secret_name``, key ``jwt.key``), from which a short-lived HS256
        token is minted per run.

        ``scim_token`` is optional; when given, apply stores it in the
        ``<cluster>-nsscache-scim-secret`` Secret the SunkCluster CR path
        requires for SCIM user provisioning, labelled for the run so destroy
        removes it. Secret values never appear in ``repr`` or messages.
    """

    def __init__(self, *, cluster_name: str,
                 nodes: List[SunkNodeGroup],
                 login_groups: Optional[List[str]] = None,
                 sunk_version: Optional[str] = None,
                 slurm_version: Optional[str] = None,
                 slurm_config: Optional[Dict[str, str]] = None,
                 restd_url: Optional[str] = None,
                 slurm_user: Optional[str] = None,
                 jwt_token: Optional[str] = None,
                 jwt_secret_name: Optional[str] = None,
                 jwt_lifespan_seconds: int = DEFAULT_JWT_LIFESPAN_SECONDS,
                 rest_api_version: str = DEFAULT_SLURM_REST_API_VERSION,
                 allow_insecure_http: bool = False,
                 scim_token: Optional[str] = None,
                 job_partition: Optional[str] = None,
                 job_account: Optional[str] = None,
                 job_working_directory: Optional[str] = None) -> None:
        """
            Construct :class:`SunkSettings`.

            :param cluster_name: The SunkCluster ``metadata.name``.
            :param nodes: The ``spec.nodes`` groups (at least one control
                plane group and one compute group).
            :param login_groups: SUNK POSIX group names for
                ``spec.login.groups``.
            :param sunk_version: Optional ``spec.sunkVersion``.
            :param slurm_version: Optional ``spec.slurmVersion``.
            :param slurm_config: Optional ``spec.slurmConfig`` pairs.
            :param restd_url: Base URL of slurmrestd, e.g.
                ``https://slurm-rest.example.net``. Required when the spec
                declares jobs.
            :param slurm_user: The Slurm user the jobs run as (the JWT
                ``sun`` claim and ``X-SLURM-USER-NAME``).
            :param jwt_token: Optional caller-minted slurmrestd token.
            :param jwt_secret_name: Name of the Secret holding the JWT
                signing key under ``jwt.key``; defaults to
                ``<cluster_name>-jwt-secret``.
            :param jwt_lifespan_seconds: Lifetime of a minted token.
            :param rest_api_version: The slurmrestd data_parser version in
                the URL, e.g. ``v0.0.44``.
            :param allow_insecure_http: Explicit opt-out that allows a
                plain ``http://`` restd_url (the token then crosses the
                network in clear text).
            :param scim_token: Optional SCIM API token for
                ``<cluster_name>-nsscache-scim-secret``.
            :param job_partition: Optional Slurm partition for the jobs.
            :param job_account: Optional Slurm account for the jobs.
            :param job_working_directory: Working directory of the jobs;
                defaults to ``/tmp``.

            :returns: ``None``.
        """
        self.cluster_name = cluster_name
        self.nodes = list(nodes)
        self.login_groups = list(login_groups) if login_groups else []
        self.sunk_version = sunk_version
        self.slurm_version = slurm_version
        self.slurm_config = dict(slurm_config) if slurm_config else {}
        self.restd_url = restd_url
        self.slurm_user = slurm_user
        self._jwt_token = jwt_token
        self.jwt_secret_name = jwt_secret_name
        self.jwt_lifespan_seconds = jwt_lifespan_seconds
        self.rest_api_version = rest_api_version
        self.allow_insecure_http = allow_insecure_http
        self._scim_token = scim_token
        self.job_partition = job_partition
        self.job_account = job_account
        self.job_working_directory = job_working_directory
        return

    @property
    def jwt_token(self) -> Optional[str]:
        """
            The caller-minted slurmrestd token, or ``None``.

            :returns: The token. Never log it.
        """
        rtnval = self._jwt_token
        return rtnval

    @property
    def scim_token(self) -> Optional[str]:
        """
            The SCIM API token, or ``None``.

            :returns: The token. Never log it.
        """
        rtnval = self._scim_token
        return rtnval

    @property
    def effective_jwt_secret_name(self) -> str:
        """
            The Secret the JWT signing key is read from.

            The SUNK docs name the operator-generated Secret
            ``<release>-jwt-secret`` for SUNK Standard (slurm parameter
            reference, ``jwt.existingSecret``) and say nothing for
            Self-Service; the default assumes the SunkCluster name takes the
            release's place and can be overridden.

            :returns: The Secret name.
        """
        if self.jwt_secret_name is not None:
            rtnval = self.jwt_secret_name
            return rtnval
        rtnval = "{}-jwt-secret".format(self.cluster_name)
        return rtnval

    def __repr__(self) -> str:
        """
            A representation without secret values.

            :returns: The representation.
        """
        jwt_shown = None if self._jwt_token is None else _SECRET_PLACEHOLDER
        scim_shown = None if self._scim_token is None else _SECRET_PLACEHOLDER
        rtnval = ("SunkSettings(cluster_name={!r}, nodes={}, restd_url={!r}, "
                  "slurm_user={!r}, jwt_token={}, scim_token={})").format(
            self.cluster_name, len(self.nodes), self.restd_url,
            self.slurm_user, jwt_shown, scim_shown)
        return rtnval

    def validate(self, *, submits_jobs: bool) -> None:
        """
            Check the settings against the documented SunkCluster rules and
            what job submission needs.

            :param submits_jobs: ``True`` when the spec declares jobs, which
                then need the slurmrestd settings.

            :returns: ``None``.

            :raises: :class:`CwValidationError` listing every problem.
        """
        problems: List[str] = []

        self._check_cluster(problems=problems)
        self._check_nodes(problems=problems)

        if submits_jobs is True:
            self._check_rest(problems=problems)

        if len(problems) > 0:
            err_msg_lines = ["The SUNK settings are not valid."]
            err_msg_lines.append("CLUSTER: {}".format(self.cluster_name))
            for problem in problems:
                err_msg_lines.append("- {}".format(problem))
            err_msg = os.linesep.join(err_msg_lines)
            raise CwValidationError(err_msg)

        return

    def _check_cluster(self, *, problems: List[str]) -> None:
        """
            Check the cluster-level fields.

            :param problems: The list problems are appended to.

            :returns: ``None``.
        """
        name = self.cluster_name
        if not isinstance(name, str) or len(name) == 0 \
                or len(name) > _CLUSTER_NAME_MAX \
                or _CLUSTER_NAME.match(name) is None:
            problems.append("cluster_name must be 1-{} lowercase letters, "
                            "digits or '-' (DNS-1123 label).".format(
                                _CLUSTER_NAME_MAX))

        secret_name = self.jwt_secret_name
        if secret_name is not None and (
                not isinstance(secret_name, str) or len(secret_name) == 0
                or len(secret_name) > 253
                or _SECRET_NAME.match(secret_name) is None):
            problems.append("jwt_secret_name must be a Kubernetes Secret name "
                            "(RFC 1123 subdomain).")

        for group in self.login_groups:
            if not isinstance(group, str) or len(group) == 0:
                problems.append("login_groups entries must be non-empty "
                                "SUNK POSIX group names.")

        for key, value in self.slurm_config.items():
            if not isinstance(key, str) or not isinstance(value, str):
                problems.append("slurm_config keys and values must be "
                                "strings (SunkCluster spec.slurmConfig is "
                                "a map of string to string).")
                break

        return

    def _check_nodes(self, *, problems: List[str]) -> None:
        """
            Check the ``spec.nodes`` groups.

            :param problems: The list problems are appended to.

            :returns: ``None``.
        """
        seen: List[str] = []
        control_planes = 0
        computes = 0

        for group in self.nodes:
            name = group.name
            if not isinstance(name, str) or len(name) == 0 \
                    or len(name) > _NODE_GROUP_NAME_MAX \
                    or _NODE_GROUP_NAME.match(name) is None:
                problems.append("node group {!r}: name must be 1-30 "
                                "characters matching "
                                "^[a-z0-9]([a-z0-9-]*[a-z0-9])?$.".format(
                                    name))
            if name in seen:
                problems.append("node group {!r}: names must be "
                                "unique.".format(name))
            seen.append(name)

            if not isinstance(group.instance_type, str) \
                    or len(group.instance_type) == 0:
                problems.append("node group {!r}: instance_type is "
                                "required.".format(name))

            if not isinstance(group.count, int) or isinstance(
                    group.count, bool) or group.count < 1:
                # count 0 on a compute entry keeps the cluster from ever
                # reporting Ready (SunkCluster reference, NodeSpec.count).
                problems.append("node group {!r}: count must be at least "
                                "1 (a compute group with count 0 never "
                                "becomes Ready).".format(name))

            if group.compute_class not in _COMPUTE_CLASSES:
                problems.append("node group {!r}: compute_class must be "
                                "'default' or 'spot'.".format(name))

            if group.control_plane is True:
                control_planes = control_planes + 1
                if group.compute_class == "spot":
                    problems.append("node group {!r}: a control-plane "
                                    "group cannot use spot "
                                    "capacity.".format(name))
            else:
                computes = computes + 1

        if control_planes == 0:
            problems.append("nodes need a group with control_plane=True "
                            "(it hosts slurmctld and the accounting "
                            "database).")
        if computes == 0:
            problems.append("nodes need at least one compute group "
                            "(control_plane=False).")

        return

    def _check_rest(self, *, problems: List[str]) -> None:
        """
            Check the slurmrestd settings job submission needs.

            :param problems: The list problems are appended to.

            :returns: ``None``.
        """
        if self.restd_url is None or len(self.restd_url) == 0:
            problems.append("restd_url is required to submit the spec's "
                            "jobs through slurmrestd.")
        else:
            parsed = urlparse(self.restd_url)
            if parsed.scheme not in ("https", "http") \
                    or len(parsed.netloc) == 0:
                problems.append("restd_url must be an absolute http(s) "
                                "URL.")
            elif parsed.scheme == "http" and self.allow_insecure_http \
                    is not True:
                problems.append("restd_url uses plain http, which sends the "
                                "Slurm token in clear text; use https or "
                                "set allow_insecure_http=True.")
            if parsed.username is not None or parsed.password is not None \
                    or len(parsed.query) > 0:
                problems.append("restd_url must not carry credentials or a "
                                "query string.")

        user = self.slurm_user
        if user is None or _POSIX_USER.match(user) is None:
            problems.append("slurm_user is required (the Slurm user name "
                            "the jobs run as).")

        if _REST_API_VERSION.match(str(self.rest_api_version)) is None:
            problems.append("rest_api_version must look like 'v0.0.44'.")

        if self._jwt_token is not None and _COMPACT_JWT.match(
                str(self._jwt_token)) is None:
            # The value itself is never put in the message.
            problems.append("jwt_token must be a compact JWT: three "
                            "base64url segments separated by '.', with no "
                            "whitespace or control characters.")

        lifespan = self.jwt_lifespan_seconds
        if not isinstance(lifespan, int) or isinstance(lifespan, bool) \
                or lifespan < 60:
            problems.append("jwt_lifespan_seconds must be an integer of at "
                            "least 60.")

        return


__all__ = ["DEFAULT_JWT_LIFESPAN_SECONDS", "DEFAULT_SLURM_REST_API_VERSION",
           "SunkNodeGroup", "SunkSettings"]
