"""
    .. module:: cwslurmrest
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: SlurmRestClient and mint_slurm_jwt — submit and read Slurm
        jobs through slurmrestd with a JWT, for the CoreWeave SUNK sub-mode.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    Sources:

    - Slurm REST API reference, https://slurm.schedmd.com/rest_api.html:
      ``POST /slurm/<ver>/job/submit`` (body ``job_submit_req``, response
      ``openapi_job_submit_response`` with ``job_id`` and ``errors``),
      ``GET /slurm/<ver>/job/{job_id}`` and ``GET /slurm/<ver>/jobs/``
      (``openapi_job_info_resp``: ``jobs[]`` with ``job_id``, ``name``,
      ``job_state`` (array), ``user_name``, ``comment``), and the
      ``X-SLURM-USER-NAME`` / ``X-SLURM-USER-TOKEN`` header keys.
    - Slurm JWT, https://slurm.schedmd.com/jwt.html ("Compatibility"):
      HS256 (RFC 7518) tokens carrying ``iat``, ``exp`` and ``sun``.
    - SUNK enables ``auth/jwt`` with the key at ``/etc/jwt/jwt.key`` (slurm
      parameter reference, ``slurmConfig`` operator defaults) and turns
      slurmrestd on with ``spec.features.restd`` (SunkCluster reference).

    The token is sent only in a header, never in a URL, a log line or an
    error message. The job submission POST is sent once and never retried
    (D31: the default never re-sends a non-idempotent request); reads are
    retried on connection failures up to the aspects' ``max_attempts``.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib
import hmac
import json
import logging
import os
import re

from typing import Any, Dict, List, Optional

import requests

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes

from ccai.provisioning.venues.coreweave.cwerrors import CwSlurmSubmitError


logger = logging.getLogger(__name__)

_REDACTED = "***"

# A compact JWS (RFC 7515 section 7.1): three base64url segments, nothing
# else; in particular no whitespace or control characters, which would make
# requests reject the header and echo the value in its error.
_COMPACT_JWT = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")


def is_compact_jwt(token: Any) -> bool:
    """
        Report whether a value is a well-formed compact JWT.

        :param token: The candidate token.

        :returns: ``True`` for three non-empty base64url segments.
    """
    rtnval = isinstance(token, str) and _COMPACT_JWT.match(token) is not None
    return rtnval


def _b64url(raw: bytes) -> str:
    """
        Unpadded base64url (RFC 7515 section 2).

        :param raw: The bytes to encode.

        :returns: The encoded text.
    """
    rtnval = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return rtnval


def mint_slurm_jwt(*, signing_key: bytes, user: str, lifespan_seconds: int,
                   now: int) -> str:
    """
        Mint an HS256 JWT slurmrestd accepts.

        :param signing_key: The cluster's JWT signing key (``jwt.key``).
        :param user: The Slurm user name (the ``sun`` claim).
        :param lifespan_seconds: Seconds until ``exp``.
        :param now: The ``iat`` Unix time.

        :returns: The compact token. Never log it.
    """
    header = {"alg": "HS256", "typ": "JWT"}
    claims = {"iat": int(now), "exp": int(now) + int(lifespan_seconds),
              "sun": user}
    signing_input = "{}.{}".format(
        _b64url(json.dumps(header, separators=(",", ":"),
                           sort_keys=True).encode("utf-8")),
        _b64url(json.dumps(claims, separators=(",", ":"),
                           sort_keys=True).encode("utf-8")))
    signature = hmac.new(signing_key, signing_input.encode("ascii"),
                         hashlib.sha256).digest()
    rtnval = "{}.{}".format(signing_input, _b64url(signature))
    return rtnval


def job_states(job: Dict[str, Any]) -> List[str]:
    """
        The ``job_state`` of a job record as a list (it is an array from
        data_parser v0.0.40 on, a string before).

        :param job: A ``jobs[]`` record.

        :returns: The state names.
    """
    state = job.get("job_state", None)
    if state is None:
        rtnval: List[str] = []
    elif isinstance(state, str):
        rtnval = [state]
    else:
        rtnval = [str(entry) for entry in state]
    return rtnval


def job_comment(job: Dict[str, Any]) -> str:
    """
        The user comment of a job record (a string, or an object whose
        ``job`` field holds it in newer data_parser versions).

        :param job: A ``jobs[]`` record.

        :returns: The comment, or ``""``.
    """
    comment = job.get("comment", None)
    if isinstance(comment, dict):
        comment = comment.get("job", None)
    rtnval = comment if isinstance(comment, str) else ""
    return rtnval


class SlurmRestClient:
    """
        A minimal slurmrestd client for job submission and job reads.
    """

    def __init__(self, *, base_url: str, api_version: str, user: str,
                 token: str, session: Optional[Any] = None) -> None:
        """
            Construct a :class:`SlurmRestClient`.

            :param base_url: The slurmrestd base URL.
            :param api_version: The data_parser version, e.g. ``v0.0.44``.
            :param user: The Slurm user (``X-SLURM-USER-NAME``).
            :param token: The JWT (``X-SLURM-USER-TOKEN``). Never logged.
            :param session: Optional ``requests.Session``-like object (test
                seam); a new session verifies TLS certificates.

            :returns: ``None``.

            :raises: :class:`CwSlurmSubmitError` (without the value) when
                the token is not a compact JWT.
        """
        if is_compact_jwt(token) is False:
            raise CwSlurmSubmitError("The Slurm token is not a compact JWT "
                                     "(three base64url segments, no "
                                     "whitespace); it is not sent.")
        self._base_url = base_url.rstrip("/")
        self._api_version = api_version
        self._user = user
        self._token = token
        self._owns_session = session is None
        self._session = session if session is not None else requests.Session()
        return

    def close(self) -> None:
        """
            Close the session when this client created it.

            :returns: ``None``.
        """
        if self._owns_session is True:
            self._session.close()
        return

    def __repr__(self) -> str:
        """
            A representation without the token.

            :returns: The representation.
        """
        rtnval = "SlurmRestClient(base_url={!r}, user={!r}, token={})".format(
            self._base_url, self._user, _REDACTED)
        return rtnval

    def _scrub(self, text: str) -> str:
        """
            Remove the token from text bound for an error message.

            :param text: The text.

            :returns: The text with the token replaced.
        """
        rtnval = text
        forms = {self._token, repr(self._token), self._token.strip(),
                 repr(self._token)[1:-1]}
        for form in sorted(forms, key=len, reverse=True):
            if len(form) >= 8:
                rtnval = rtnval.replace(form, _REDACTED)
        # Defence in depth: a JWT-shaped run in arbitrary text.
        rtnval = re.sub(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."
                        r"[A-Za-z0-9_-]{8,}", _REDACTED, rtnval)
        return rtnval

    def _path(self, suffix: str) -> str:
        """
            Build a ``/slurm/<ver>/...`` path.

            :param suffix: The path below the version.

            :returns: The path.
        """
        rtnval = "/slurm/{}/{}".format(self._api_version, suffix)
        return rtnval

    def _headers(self) -> Dict[str, str]:
        """
            The authentication headers.

            :returns: The header dict. Never log it.
        """
        rtnval = {"X-SLURM-USER-NAME": self._user,
                  "X-SLURM-USER-TOKEN": self._token,
                  "Accept": "application/json"}
        return rtnval

    def _fail(self, *, what: str, path: str, status: Optional[int],
              detail: List[str]) -> None:
        """
            Raise :class:`CwSlurmSubmitError` for a failed request.

            :param what: What was being done.
            :param path: The request path.
            :param status: The HTTP status, if any.
            :param detail: Detail lines (scrubbed here).

            :raises: :class:`CwSlurmSubmitError`.
        """
        err_msg_lines = ["slurmrestd {} failed.".format(what)]
        err_msg_lines.append("URL: {}{}".format(self._base_url, path))
        if status is not None:
            err_msg_lines.append("STATUS: {}".format(status))
        for line in detail:
            err_msg_lines.append(self._scrub(line))
        err_msg = os.linesep.join(err_msg_lines)
        raise CwSlurmSubmitError(err_msg)

    @staticmethod
    def _error_lines(payload: Any) -> List[str]:
        """
            The Slurm ``errors[]`` of a response as text lines.

            :param payload: The decoded response.

            :returns: One line per error.
        """
        rtnval: List[str] = []
        if not isinstance(payload, dict):
            return rtnval
        for entry in payload.get("errors", None) or []:
            if isinstance(entry, dict):
                rtnval.append("SLURM ERROR: {} ({}): {}".format(
                    entry.get("error", ""), entry.get("error_number", ""),
                    entry.get("description", "")))
            else:
                rtnval.append("SLURM ERROR: {}".format(entry))
        return rtnval

    def _send(self, *, method: str, path: str, what: str,
              aspects: AspectsKubernetes,
              body: Optional[Dict[str, Any]] = None,
              may_retry: bool = False) -> Any:
        """
            Send one request and decode the JSON response.

            :param method: ``GET`` or ``POST``.
            :param path: The request path.
            :param what: What is being done (for messages).
            :param aspects: ``timeout_seconds`` per request; ``max_attempts``
                bounds the retries of a read.
            :param body: Optional JSON body.
            :param may_retry: ``True`` for an idempotent read.

            :returns: The decoded response.

            :raises: :class:`CwSlurmSubmitError`.
        """
        attempts = 1
        if may_retry is True:
            attempts = max(1, int(getattr(aspects, "max_attempts", 1) or 1))

        url = "{}{}".format(self._base_url, path)
        response = None
        failure: Optional[str] = None
        for attempt in range(attempts):
            failure = None
            try:
                response = self._session.request(
                    method, url, json=body, headers=self._headers(),
                    timeout=aspects.timeout_seconds)
                break
            except (requests.ConnectionError, requests.Timeout) as conn_error:
                # Only the class name: the text of a requests exception can
                # quote header values (e.g. InvalidHeader repr()s the value).
                failure = "DETAIL: {} on {} {}".format(
                    type(conn_error).__name__, method, path)
            except requests.RequestException as req_error:
                failure = "DETAIL: {} on {} {}".format(
                    type(req_error).__name__, method, path)
                break

        if failure is not None:
            # Raised outside the except blocks so the requests exception,
            # which holds the prepared request and its headers (the token),
            # is not chained onto the error as its context.
            self._fail(what=what, path=path, status=None, detail=[failure])

        status = getattr(response, "status_code", 0)
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if status < 200 or status >= 300:
            detail = self._error_lines(payload)
            if len(detail) == 0:
                text = str(getattr(response, "text", "") or "")[:500]
                detail = ["DETAIL: {}".format(text)]
            self._fail(what=what, path=path, status=status, detail=detail)

        errors = self._error_lines(payload)
        if len(errors) > 0:
            self._fail(what=what, path=path, status=status, detail=errors)

        if not isinstance(payload, dict):
            self._fail(what=what, path=path, status=status,
                       detail=["DETAIL: the response is not a JSON object."])

        rtnval = payload
        return rtnval

    def submit_job(self, *, body: Dict[str, Any],
                   aspects: AspectsKubernetes) -> int:
        """
            Submit one batch job (sent once, never retried).

            :param body: The ``job_submit_req`` body.
            :param aspects: Supplies ``timeout_seconds``.

            :returns: The Slurm job id.

            :raises: :class:`CwSlurmSubmitError` on any failure.
        """
        path = self._path("job/submit")
        job_name = (body.get("job", None) or {}).get("name", "")
        payload = self._send(method="POST", path=path,
                             what="job submission ({})".format(job_name),
                             aspects=aspects, body=body, may_retry=False)
        job_id = payload.get("job_id", None)
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            self._fail(what="job submission ({})".format(job_name), path=path,
                       status=None,
                       detail=["DETAIL: the response has no job_id."])
        logger.info("Submitted Slurm job %s as job id %s.", job_name, job_id)
        rtnval = job_id
        return rtnval

    def get_job(self, *, job_id: int,
                aspects: AspectsKubernetes) -> Optional[Dict[str, Any]]:
        """
            Read one job.

            :param job_id: The Slurm job id.
            :param aspects: ``timeout_seconds`` and ``max_attempts``.

            :returns: The ``jobs[0]`` record, or ``None`` when absent.
        """
        payload = self._send(method="GET",
                             path=self._path("job/{}".format(int(job_id))),
                             what="job read ({})".format(job_id),
                             aspects=aspects, may_retry=True)
        jobs = payload.get("jobs", None) or []
        rtnval = dict(jobs[0]) if len(jobs) > 0 else None
        return rtnval

    def list_jobs(self, *, aspects: AspectsKubernetes) -> List[Dict[str, Any]]:
        """
            List the jobs slurmctld still knows about.

            :param aspects: ``timeout_seconds`` and ``max_attempts``.

            :returns: The ``jobs[]`` records.
        """
        payload = self._send(method="GET", path=self._path("jobs/"),
                             what="job listing", aspects=aspects,
                             may_retry=True)
        rtnval = [dict(job) for job in (payload.get("jobs", None) or [])]
        return rtnval


__all__ = ["SlurmRestClient", "is_compact_jwt", "job_comment", "job_states",
           "mint_slurm_jwt"]
