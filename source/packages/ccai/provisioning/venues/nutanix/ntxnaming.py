"""
    .. module:: ntxnaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-id / resource-name helpers for the Nutanix venue
               provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, List, Optional

from ccai.provisioning.venues.runscope import (
    RunResourceMatch, classify_run_resource, raise_foreign_resource_conflict,
    run_scoped_name, run_scoped_token
)


# Prism Category Name carrying the provisioning run id on owned entities.
RUN_ID_CATEGORY = "codecraftai-run-id"


def run_id_short(*, run_id: str) -> str:
    """
        Return the short form of a run id used in resource-name suffixes.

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


# Venue-side names are kept within 63 characters.
NTX_NAME_MAX = 63

# Category value marking a VM as a member of a security group's policy.
SG_MEMBER_VALUE = "member"


def resource_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the venue-side Prism resource name from a spec name and
        run id.

        Every VM / Subnet / VPC / Volume Group / Flow policy a run creates is
        named ``<spec-name>-<token>``, where the token is a hash of the FULL
        run id, so two runs (or two venues' default run ids) sharing a
        prefix never get the same name.

        :param spec_name: The neutral resource name.
        :param run_id: The provisioning run id.

        :returns: The composed venue-side resource name.
    """
    rtnval = run_scoped_name(base=spec_name, run_id=run_id,
                             max_length=NTX_NAME_MAX)
    return rtnval


def legacy_resource_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the ``<spec-name>-<run-id[:8]>`` name used by releases before
        the run-scoped names.  Only VMs carry a run-id marker (the run-id
        Category), so only a legacy-named VM is ever matched (D42 P1).

        :param spec_name: The neutral resource name.
        :param run_id: The provisioning run id.

        :returns: The legacy venue-side name.
    """
    rtnval = "{}-{}".format(spec_name, run_id_short(run_id=run_id))
    return rtnval


def run_name_suffix(*, run_id: str) -> str:
    """
        Return the ``-<token>`` suffix every run-scoped name ends with; used
        to recognise a run's entities when destroying without a spec.

        :param run_id: The provisioning run id.

        :returns: The suffix.
    """
    rtnval = "-" + run_scoped_token(run_id=run_id)
    return rtnval


def sg_category_key(*, sg_name: str, run_id: Optional[str] = None) -> str:
    """
        Return the Prism Category key that marks the VMs a security group's
        Flow policy protects (the policy's ``target_group``).

        :param sg_name: The neutral security-group name.
        :param run_id: The provisioning run id (``None`` for the bare key).

        :returns: The Category key.
    """
    base = "ccai-sg-{}".format(sg_name)
    if run_id is None:
        rtnval = base[:NTX_NAME_MAX]
        return rtnval
    rtnval = run_scoped_name(base=base, run_id=run_id,
                             max_length=NTX_NAME_MAX)
    return rtnval


def find_run_vm(*, live_vms: List[Any], spec_name: str, run_id: str,
                category_translator: Any) -> Optional[Any]:
    """
        Find the run's live VM for a spec instance.

        The VM must carry this run's id in its run-id Category: under the
        run-scoped name, or under the legacy name (D42 P1).  A VM with the
        run-scoped name but another run's Category is never adopted
        (D42 P2).

        :param live_vms: The live NutanixVm records.
        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.
        :param category_translator: The :class:`NtxCategoryTranslator`.

        :returns: The run's NutanixVm, or ``None``.

        :raises: ProvisioningOwnershipError for a same-named VM of another
            owner.
    """
    current = resource_name_for(spec_name=spec_name, run_id=run_id)
    legacy = legacy_resource_name_for(spec_name=spec_name, run_id=run_id)
    for vm in live_vms:
        marker = category_translator.run_id_of(vm=vm)
        match = classify_run_resource(
            name=vm.name, current_name=current,
            marker=marker if len(marker) > 0 else None,
            run_markers=[run_id], legacy_names=[legacy],
            require_marker=True)
        if match == RunResourceMatch.FOREIGN:
            raise_foreign_resource_conflict(
                kind="vm", name=vm.name, marker=marker, run_id=run_id,
                venue_name="nutanix")
        if match in (RunResourceMatch.CURRENT, RunResourceMatch.LEGACY):
            rtnval: Optional[Any] = vm
            return rtnval
    rtnval = None
    return rtnval


__all__ = ["NTX_NAME_MAX", "RUN_ID_CATEGORY", "SG_MEMBER_VALUE",
           "find_run_vm", "legacy_resource_name_for", "resource_name_for",
           "run_id_short", "run_name_suffix", "sg_category_key"]
