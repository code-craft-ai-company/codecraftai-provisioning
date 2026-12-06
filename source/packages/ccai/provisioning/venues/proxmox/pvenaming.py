"""
    .. module:: pvenaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-id / tag / VM-name helpers for the Proxmox VE
               venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import re

from typing import Any, Dict, Optional

from ccai.provisioning.venues.runscope import run_scoped_name


# Proxmox VE tags must match ``[a-z0-9_][a-z0-9_\-\+\.]*`` (pve-common
# ``$PVE_TAG_RE``); an ``=`` is refused.  The ownership tags below are legal
# tags.  The ``key=value`` tags of earlier releases are only read.
OWNER_TAG: str = "codecraftai-provisioning"

# Prefix of the per-run tag (``ccai-run-<sanitised id>-<hash>``).
RUN_ID_TAG_PREFIX: str = "ccai-run-"

# Ownership tags written by releases before the legal encoding (never
# accepted by Proxmox; kept so a VM that carries one is still recognised).
LEGACY_OWNER_TAG: str = "codecraftai-owned-by=codecraftai-provisioning"
LEGACY_RUN_ID_TAG_PREFIX: str = "codecraftai-run-id="

# Proxmox tags and VM names are kept within 63 characters.
PVE_NAME_MAX: int = 63

_TAG_CHAR_RE = re.compile(r"[^a-z0-9_\-\.]+")


def _sanitise_run_id(*, run_id: str) -> str:
    """
        Reduce a run id to the Proxmox tag character set.

        :param run_id: The provisioning run id.

        :returns: The lower-cased id with other characters replaced by '-'.
    """
    rtnval = _TAG_CHAR_RE.sub("-", run_id.lower()).strip("-")
    return rtnval


def run_id_tag(*, run_id: str) -> str:
    """
        Compose the per-run discriminator Proxmox tag.

        The readable part is the sanitised run id; the trailing hash of the
        FULL run id keeps two run ids that sanitise alike (``Run_A`` /
        ``run-a``) apart.

        :param run_id: The provisioning run id.

        :returns: A legal tag ``ccai-run-<sanitised>-<hash>``.
    """
    rtnval = run_scoped_name(
        base="{}{}".format(RUN_ID_TAG_PREFIX,
                           _sanitise_run_id(run_id=run_id)),
        run_id=run_id, max_length=PVE_NAME_MAX)
    return rtnval


def legacy_run_id_tag(*, run_id: str) -> str:
    """
        Compose the ``codecraftai-run-id=<id>`` tag of earlier releases.

        :param run_id: The provisioning run id.

        :returns: The legacy tag string.
    """
    rtnval = "{}{}".format(LEGACY_RUN_ID_TAG_PREFIX, run_id)
    return rtnval


def is_ownership_tag(*, tag: str) -> bool:
    """
        Return whether a tag is one of the venue's own ownership tags.

        :param tag: A Proxmox tag.

        :returns: ``True`` for the owner / run tags (current or legacy).
    """
    rtnval = (tag in (OWNER_TAG, LEGACY_OWNER_TAG)
              or tag.startswith(RUN_ID_TAG_PREFIX)
              or tag.startswith(LEGACY_RUN_ID_TAG_PREFIX))
    return rtnval


def has_run_id_tag(*, tags: list, run_id: str) -> bool:
    """
        Return whether a Proxmox tag list carries the run's tag (current, or
        the legacy ``codecraftai-run-id=<id>`` form).

        :param tags: The Proxmox tag-string list.
        :param run_id: The provisioning run id.

        :returns: ``True`` when the run-id tag is present.
    """
    rtnval = False
    if tags is not None:
        wanted = (run_id_tag(run_id=run_id),
                  legacy_run_id_tag(run_id=run_id))
        lowered = set(str(tag).lower() for tag in tags)
        for tag in wanted:
            if tag.lower() in lowered:
                rtnval = True
    return rtnval


def vm_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the venue-side VM name from a spec name and run id.

        Proxmox VM names must be DNS labels; the name is
        ``<spec-name>-<hash of the full run id>`` so two runs whose ids share
        a prefix never get the same name.

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The composed venue-side VM name.
    """
    rtnval = run_scoped_name(base=spec_name, run_id=run_id,
                             max_length=PVE_NAME_MAX)
    return rtnval


def legacy_vm_name_for(*, spec_name: str, run_id: str) -> str:
    """
        Compose the ``<spec-name>-<run-id[:8]>`` VM name of earlier releases.

        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The legacy VM name.
    """
    rtnval = "{}-{}".format(spec_name, run_id_short(run_id=run_id))
    return rtnval


def run_vm_for(*, live_by_name: Dict[str, Any], spec_name: str,
               run_id: str) -> Optional[Any]:
    """
        Pick the run-owned VM (already filtered by the run tag) for a spec
        instance: the run-scoped name, else the legacy name (D42 P1).

        :param live_by_name: Run-tagged VMs keyed by name.
        :param spec_name: The neutral instance name.
        :param run_id: The provisioning run id.

        :returns: The VM-status record, or ``None``.
    """
    current = live_by_name.get(vm_name_for(spec_name=spec_name,
                                           run_id=run_id), None)
    if current is not None:
        return current
    rtnval = live_by_name.get(legacy_vm_name_for(spec_name=spec_name,
                                                 run_id=run_id), None)
    return rtnval


def cidata_iso_name(*, vm_name: str) -> str:
    """
        Return the file name of a VM's NoCloud seed ISO on the ISO storage.

        :param vm_name: The venue-side VM name.

        :returns: The ISO file name.
    """
    rtnval = "ccai-{}-cidata.iso".format(vm_name)
    return rtnval


def run_id_short(*, run_id: str) -> str:
    """
        Return the short form of a run id used in legacy VM names.

        :param run_id: The provisioning run id.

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
