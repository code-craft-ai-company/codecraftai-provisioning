"""
    .. module:: runscope
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-identity helpers for the venue provisioners: the
        required run id (D42 P6), run-scoped venue-side names, and matching
        of current / legacy names against a resource's run-id marker
        (D42 P1 / P2).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    Every venue derives its venue-side names and ownership markers from the
    run id the engine seeds onto ``aspects.runid``.  The helpers here keep
    that derivation in one place:

    * :func:`require_runid` returns the run id or raises; venues no longer
      fall back to a constant ``<provider>-<venue>`` id, which made every run
      on one venue share (and destroy) the same resources.
    * :func:`run_scoped_token` / :func:`run_scoped_name` build short,
      collision-resistant names from a hash of the FULL run id, so two run
      ids that share a prefix never map to the same name.
    * :func:`classify_run_resource` decides whether a resource found on the
      venue belongs to this run: a current (run-scoped) name, or a legacy
      name from before the rename whose run-id marker matches.  A resource
      with the current name and a foreign marker is a conflict, never
      adopted (:func:`raise_foreign_resource_conflict`).
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import enum
import hashlib
import os

from typing import Any, Collection, Iterable, Optional

from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.provisioning.provisioningownershiperror import (
    ProvisioningOwnershipError
)


DEFAULT_RUN_TOKEN_LENGTH: int = 8


def require_runid(*, aspects: Any, venue_name: str) -> str:
    """
        Return the run id carried by ``aspects`` or raise.

        The engine always seeds ``aspects.runid`` before PLAN (D42 P6).  A
        venue called without one (for example a destroy or inventory issued
        directly with fresh aspects) cannot tell its resources from another
        run's, so it refuses instead of guessing.

        :param aspects: ProvisioningAspects (or a dict / None in tests).
        :param venue_name: Venue name, for the error message.

        :returns: The non-empty run id string.

        :raises: SchemaSemanticError when no run id is set.
    """
    candidate: Optional[Any] = None
    if isinstance(aspects, dict):
        candidate = aspects.get("runid", None)
    elif aspects is not None:
        candidate = getattr(aspects, "runid", None)

    if candidate is None or len(str(candidate)) == 0:
        err_msg_lines = ["A run id is required: set aspects.runid (the "
                         "ProvisioningEngine seeds it automatically)."]
        err_msg_lines.append("VENUE: {}".format(venue_name))
        err_msg = os.linesep.join(err_msg_lines)
        raise SchemaSemanticError(err_msg)

    rtnval = str(candidate)
    return rtnval


def run_scoped_token(*, run_id: str,
                     length: int = DEFAULT_RUN_TOKEN_LENGTH) -> str:
    """
        Short lower-case hex token derived from the FULL run id.

        :param run_id: The run identifier.
        :param length: Number of hex characters (1..64).

        :returns: The first ``length`` hex characters of sha256(run_id).

        :raises: SchemaSemanticError on an empty run id or a bad length.
    """
    if run_id is None or len(run_id) == 0:
        raise SchemaSemanticError("run_scoped_token requires a run id.")
    if length < 1 or length > 64:
        raise SchemaSemanticError(
            "run_scoped_token length must be 1..64, got {}.".format(length)
        )
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    rtnval = digest[:length]
    return rtnval


def run_scoped_name(*, base: str, run_id: str, max_length: int,
                    separator: str = "-",
                    token_length: int = DEFAULT_RUN_TOKEN_LENGTH) -> str:
    """
        Build ``<base><separator><token>`` that fits in ``max_length``.

        The token (see :func:`run_scoped_token`) is always kept whole; the
        base is truncated when the result would be too long, so the name
        stays unique per run even for long bases.

        :param base: The readable part of the name (already in the venue's
                     character set).
        :param run_id: The run identifier.
        :param max_length: The venue's maximum name length.
        :param separator: Separator between base and token ("" allowed).
        :param token_length: Number of hex characters in the token.

        :returns: The run-scoped name.

        :raises: SchemaSemanticError when ``max_length`` cannot hold the
                 token and separator.
    """
    token = run_scoped_token(run_id=run_id, length=token_length)
    room = max_length - len(token) - len(separator)
    if room < 1:
        err_msg_lines = ["run_scoped_name: max_length too small for the "
                         "run token."]
        err_msg_lines.append("MAX_LENGTH: {}".format(max_length))
        err_msg_lines.append("TOKEN_LENGTH: {}".format(token_length))
        err_msg = os.linesep.join(err_msg_lines)
        raise SchemaSemanticError(err_msg)
    trimmed = base[:room].rstrip("-_.")
    if len(trimmed) == 0:
        trimmed = base[:room]
    rtnval = "{}{}{}".format(trimmed, separator, token)
    return rtnval


class RunResourceMatch(enum.Enum):
    """
        Outcome of :func:`classify_run_resource`.
    """

    NONE = "none"
    """ The resource is not this run's (different name, or a legacy name
        whose marker belongs to another run). Ignore it. """

    CURRENT = "current"
    """ Current run-scoped name and a matching (or absent) marker. """

    LEGACY = "legacy"
    """ A pre-rename name whose run-id marker matches this run (D42 P1):
        plan, destroy and inventory treat it as this run's resource. """

    FOREIGN = "foreign"
    """ Current name but another run's marker (D42 P2): never adopted;
        apply raises. """


def classify_run_resource(*, name: str, current_name: str,
                          marker: Optional[str],
                          run_markers: Collection[str],
                          legacy_names: Iterable[str] = (),
                          require_marker: bool = False) -> RunResourceMatch:
    """
        Decide whether a venue resource belongs to this run.

        :param name: The name of the resource found on the venue.
        :param current_name: The run-scoped name this run uses now.
        :param marker: The run-id marker read from the resource (tag, label,
                       description field), or None when it carries none.
        :param run_markers: Every marker value that means "this run" (for
                            example the raw run id and its label-sanitised
                            form).
        :param legacy_names: Names the venue used before the rename.
        :param require_marker: When True a current-name resource without a
                               marker is FOREIGN rather than CURRENT.

        :returns: A :class:`RunResourceMatch`.
    """
    accepted = set(run_markers)
    marker_matches = marker is not None and marker in accepted

    if name == current_name:
        if marker_matches:
            rtnval = RunResourceMatch.CURRENT
        elif marker is None and not require_marker:
            rtnval = RunResourceMatch.CURRENT
        else:
            rtnval = RunResourceMatch.FOREIGN
        return rtnval

    if name in set(legacy_names) and marker_matches:
        rtnval = RunResourceMatch.LEGACY
        return rtnval

    rtnval = RunResourceMatch.NONE
    return rtnval


def raise_foreign_resource_conflict(*, kind: str, name: str,
                                    marker: Optional[str], run_id: str,
                                    venue_name: str) -> None:
    """
        Raise the D42 P2 conflict for a same-named resource of another run.

        :param kind: Resource kind (``bucket``, ``storage_account``, ...).
        :param name: The venue-side name.
        :param marker: The foreign run-id marker found on the resource.
        :param run_id: This run's id.
        :param venue_name: Venue name.

        :raises: ProvisioningOwnershipError (always).
    """
    err_msg_lines = ["A resource with this run's name belongs to another "
                     "owner; it is never adopted."]
    err_msg_lines.append("VENUE: {}".format(venue_name))
    err_msg_lines.append("KIND: {}".format(kind))
    err_msg_lines.append("NAME: {}".format(name))
    err_msg_lines.append("RUN_ID: {}".format(run_id))
    err_msg_lines.append("FOUND_MARKER: {!r}".format(marker))
    err_msg = os.linesep.join(err_msg_lines)
    raise ProvisioningOwnershipError(err_msg)


__all__ = [
    "DEFAULT_RUN_TOKEN_LENGTH",
    "RunResourceMatch",
    "classify_run_resource",
    "raise_foreign_resource_conflict",
    "require_runid",
    "run_scoped_name",
    "run_scoped_token",
]
