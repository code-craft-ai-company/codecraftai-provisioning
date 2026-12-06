"""
    .. module:: rpnaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RunPod resource-naming helpers — every pod and volume is named
        ``<spec-name>-<run-suffix>``, where the run suffix carries a hash of
        the full run id, so a run's resources can be discovered and reclaimed
        without matching another run's.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib


# Hex digits of the SHA-256 of the full run id carried in every run-scoped
# name. Two run ids sharing their first eight characters (``training-run-17``
# and ``training-run-18``) still produce different names.
_RUN_HASH_LENGTH = 10


def run_suffix(*, run_id: str) -> str:
    """
        Compose the run-scoped name suffix for a run.

        The suffix keeps the readable first eight characters of the run id and
        appends a hash of the full run id, so runs whose ids share a prefix do
        not collide.

        :param run_id: The full ccai run identifier.

        :returns: The ``<run-id[:8]>-<hash>`` suffix.
    """
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    rtnval = "{}-{}".format(run_id[0:8], digest[0:_RUN_HASH_LENGTH])
    return rtnval


def run_pod_name(*, workload_name: str, run_id: str) -> str:
    """
        Compose the run-scoped RunPod pod name for a workload.

        :param workload_name: The neutral workload name.
        :param run_id: The full ccai run identifier.

        :returns: The composed pod name.
    """
    rtnval = "{}-{}".format(workload_name, run_suffix(run_id=run_id))
    return rtnval


def run_volume_name(*, volume_name_base: str, run_id: str) -> str:
    """
        Compose the run-scoped RunPod network-volume name for a volume request.

        :param volume_name_base: The neutral volume name.
        :param run_id: The full ccai run identifier.

        :returns: The composed volume name.
    """
    rtnval = "{}-{}".format(volume_name_base, run_suffix(run_id=run_id))
    return rtnval


def pod_name(*, workload_name: str, run_id_short: str) -> str:
    """
        Compose the legacy ``<workload>-<run-id[:8]>`` pod name used by
        releases before the run-scoped names.

        Kept so pods of runs applied by those releases can still be matched
        (only together with the run's sidecar record, see
        :mod:`rpownership`). New pods are named by :func:`run_pod_name`.

        :param workload_name: The neutral workload name.
        :param run_id_short: The short run-id prefix.

        :returns: The composed legacy pod name.
    """
    rtnval = "{}-{}".format(workload_name, run_id_short)
    return rtnval


def volume_name(*, volume_name_base: str, run_id_short: str) -> str:
    """
        Compose the legacy ``<volume>-<run-id[:8]>`` network-volume name used
        by releases before the run-scoped names. New volumes are named by
        :func:`run_volume_name`.

        :param volume_name_base: The neutral volume name.
        :param run_id_short: The short run-id prefix.

        :returns: The composed legacy volume name.
    """
    rtnval = "{}-{}".format(volume_name_base, run_id_short)
    return rtnval


def belongs_to_run(*, resource_name: str, run_id_short: str) -> bool:
    """
        Report whether a RunPod resource name carries a run-id suffix.

        Deprecated: a bare suffix test matches every run whose id shares the
        same first eight characters. The venue matches exact spec-derived
        names instead (:mod:`rpownership`); this helper is kept for callers
        of the public module only.

        :param resource_name: The RunPod resource name.
        :param run_id_short: The short run-id prefix.

        :returns: ``True`` when the name carries the run-id suffix.
    """
    if resource_name is None:
        rtnval = False
        return rtnval

    suffix = "-{}".format(run_id_short)
    rtnval = resource_name.endswith(suffix)
    return rtnval


__all__ = ["run_suffix", "run_pod_name", "run_volume_name", "pod_name",
           "volume_name", "belongs_to_run"]
