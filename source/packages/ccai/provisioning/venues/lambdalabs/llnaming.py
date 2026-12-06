"""
    .. module:: llnaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-id / instance-name helpers for the Lambda Labs
               venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []

from ccai.provisioning.venues.runscope import run_scoped_name


def run_id_short(*, run_id: str) -> str:
    """
        Return the short form of a run id used in instance-name suffixes.

        :param run_id: The full provisioning run id.

        :returns: The first eight characters of the run id.
    """
    if run_id is None:
        rtnval = "run"
        return rtnval
    if len(run_id) <= 8:
        rtnval = run_id
        return rtnval
    rtnval = run_id[:8]
    return rtnval


# Lambda Labs instance names are limited to 64 characters.
LL_NAME_MAX = 64


def instance_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the venue-side instance name from a spec name and run id.

        Lambda Labs has no native tag field, so the run is encoded into the
        instance ``name`` as ``<spec-name>-<token>``, where the token is a
        hash of the FULL run id: two runs whose ids share a prefix (or two
        venues' default run ids) never get the same name.

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The composed venue-side instance name.
    """
    rtnval = run_scoped_name(base=spec_name, run_id=run_id,
                             max_length=LL_NAME_MAX)
    return rtnval


def legacy_instance_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the ``<spec-name>-<run-id[:8]>`` name used by releases before
        the run-scoped names.

        Runs sharing a run-id prefix produce the same legacy name, so a
        legacy-named instance is this run's only when the run's sidecar
        records its id (see :mod:`llownership`).

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The legacy venue-side instance name.
    """
    rtnval = "{}-{}".format(spec_name, run_id_short(run_id=run_id))
    return rtnval


__all__ = ["LL_NAME_MAX", "instance_name_for", "legacy_instance_name_for",
           "run_id_short"]
