"""
    .. module:: xennaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-id / VM-name helpers for the XCP-ng venue
        provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []

from typing import Any, List, Optional

from ccai.provisioning.venues.runscope import (
    RunResourceMatch, classify_run_resource, raise_foreign_resource_conflict,
    run_scoped_name
)


def run_id_short(*, run_id: str) -> str:
    """
        Return the short form of a run id used in VM-name suffixes.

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


# XAPI name_labels have no hard limit; keep names readable in XenOrchestra.
XEN_NAME_MAX = 63


def vm_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the venue-side VM name_label from a spec name and run id.

        The run is encoded into the VM ``name_label`` as
        ``<spec-name>-<token>``, where the token is a hash of the FULL run id,
        so two runs (or two venues' default run ids) sharing a prefix never
        produce the same name.  Ownership is still confirmed through the
        run id in ``other_config`` (see :func:`find_run_vm`).

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The composed venue-side VM name_label.
    """
    rtnval = run_scoped_name(base=spec_name, run_id=run_id,
                             max_length=XEN_NAME_MAX)
    return rtnval


def legacy_vm_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the ``<spec-name>-<run-id[:8]>`` VM name_label used by
        releases before the run-scoped names.

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The legacy VM name_label.
    """
    rtnval = "{}-{}".format(spec_name, run_id_short(run_id=run_id))
    return rtnval


def volume_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the venue-side VDI name_label from a spec name and run id.

        :param spec_name: The neutral volume name.
        :param run_id: The provisioning run id.

        :returns: The composed venue-side VDI name_label.
    """
    rtnval = run_scoped_name(base=spec_name, run_id=run_id,
                             max_length=XEN_NAME_MAX)
    return rtnval


def legacy_volume_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the ``<spec-name>-<run-id[:8]>`` VDI name_label used by
        releases before the run-scoped names.

        :param spec_name: The neutral volume name.
        :param run_id: The provisioning run id.

        :returns: The legacy VDI name_label.
    """
    rtnval = "{}-{}".format(spec_name, run_id_short(run_id=run_id))
    return rtnval


def run_vdi_description(*, run_id: str) -> str:
    """
        Return the ``name_description`` stamped on every VDI the run creates.

        :param run_id: The provisioning run id.

        :returns: The description.
    """
    rtnval = "ccai run {}".format(run_id)
    return rtnval


def find_run_vm(*, live_vms: List[Any], spec_name: str, run_id: str,
                translator: Any) -> Optional[Any]:
    """
        Find the run's live VM for a spec instance.

        The VM must carry this run's id in ``other_config``: under the
        run-scoped name, or under the legacy name (D42 P1).  A VM with the
        run-scoped name but another run's id is never adopted or recreated
        (D42 P2).

        :param live_vms: The live XenVm records.
        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.
        :param translator: The :class:`XenTagTranslator` (``run_id_of``).

        :returns: The run's XenVm, or ``None``.

        :raises: ProvisioningOwnershipError for a same-named VM of another
            owner.
    """
    current = vm_name_for(spec_name=spec_name, run_id=run_id)
    legacy = legacy_vm_name_for(spec_name=spec_name, run_id=run_id)
    for vm in live_vms:
        marker = translator.run_id_of(vm_record=vm)
        match = classify_run_resource(
            name=vm.name_label, current_name=current,
            marker=marker if len(marker) > 0 else None,
            run_markers=[run_id], legacy_names=[legacy],
            require_marker=True)
        if match == RunResourceMatch.FOREIGN:
            raise_foreign_resource_conflict(
                kind="vm", name=vm.name_label, marker=marker,
                run_id=run_id, venue_name="xcpng")
        if match in (RunResourceMatch.CURRENT, RunResourceMatch.LEGACY):
            rtnval: Optional[Any] = vm
            return rtnval
    rtnval = None
    return rtnval


__all__ = ["XEN_NAME_MAX", "find_run_vm", "legacy_vm_name_for",
           "legacy_volume_name_for", "run_id_short", "run_vdi_description",
           "vm_name_for", "volume_name_for"]
