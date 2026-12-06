"""
    .. module:: lvnaming
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared run-id / resource-name helpers for the libvirt venue
               provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Optional

from ccai.provisioning.venues.runscope import run_scoped_token


#: Hex characters of sha256(run id) used in venue-side names (MYT-086).
RUN_TOKEN_LENGTH = 12


def run_id_short(*, run_id: str) -> str:
    """
        Return the LEGACY short form of a run id (its first eight
        characters), used in resource names created before 1.4.

        Two run ids sharing a prefix map to the same value, which is why
        new names use :func:`run_token` instead (MYT-086); this form is kept
        only to find a run's pre-rename resources (D42 P1).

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


def run_token(*, run_id: str) -> str:
    """
        Return the run token used in venue-side names: a hash of the FULL
        run id, so distinct run ids never share names.

        :param run_id: The full provisioning run id.

        :returns: ``RUN_TOKEN_LENGTH`` lower-case hex characters.
    """
    rtnval = run_scoped_token(run_id=run_id, length=RUN_TOKEN_LENGTH)
    return rtnval


def run_suffix(*, run_id: str, legacy: bool = False) -> str:
    """
        Return the ``-<token>`` suffix of a run's venue-side names.

        :param run_id: The full provisioning run id.
        :param legacy: Whether to return the pre-1.4 suffix.

        :returns: The suffix, including the leading dash.
    """
    if legacy is True:
        rtnval = "-" + run_id_short(run_id=run_id)
        return rtnval
    rtnval = "-" + run_token(run_id=run_id)
    return rtnval


def resource_name_for(*, spec_name: str, run_id: str,
                      legacy: bool = False) -> str:
    """
        Compose the venue-side libvirt resource name from a spec name and
        run id.

        Every Domain / Network / Volume created by a run carries a stable
        name of the form ``<spec-name>-<run-token>`` so pre-create lookups by
        name can distinguish CREATE from SKIP.

        :param spec_name: The neutral resource name.
        :param run_id: The provisioning run id.
        :param legacy: Compose the pre-1.4 ``<spec-name>-<run_id[:8]>`` name.

        :returns: The composed venue-side resource name.
    """
    rtnval = "{}{}".format(spec_name, run_suffix(run_id=run_id,
                                                 legacy=legacy))
    return rtnval


def spec_name_from(*, venue_name: str, run_id: str,
                   legacy: bool = False) -> Optional[str]:
    """
        Recover the spec name from a venue-side resource name.

        :param venue_name: The venue-side name.
        :param run_id: The provisioning run id.
        :param legacy: Whether the name uses the pre-1.4 suffix.

        :returns: The spec name, or None when the name lacks the suffix.
    """
    suffix = run_suffix(run_id=run_id, legacy=legacy)
    if not venue_name.endswith(suffix) or len(venue_name) == len(suffix):
        rtnval: Optional[str] = None
        return rtnval
    rtnval = venue_name[:-len(suffix)]
    return rtnval


def seed_volume_name_for(*, instance_spec_name: str, run_id: str,
                         legacy: bool = False) -> str:
    """
        Compose the cloud-init seed-ISO volume name for a domain.

        :param instance_spec_name: The neutral instance name.
        :param run_id: The provisioning run id.
        :param legacy: Compose the pre-1.4 name.

        :returns: The seed-ISO volume name.
    """
    base = resource_name_for(spec_name=instance_spec_name, run_id=run_id,
                             legacy=legacy)
    rtnval = "{}-seed.iso".format(base)
    return rtnval


def boot_volume_name_for(*, instance_spec_name: str, run_id: str,
                         legacy: bool = False) -> str:
    """
        Compose the boot (root) volume name for a domain.

        :param instance_spec_name: The neutral instance name.
        :param run_id: The provisioning run id.
        :param legacy: Compose the pre-1.4 name.

        :returns: The boot volume name.
    """
    base = resource_name_for(spec_name=instance_spec_name, run_id=run_id,
                             legacy=legacy)
    rtnval = "{}-boot.qcow2".format(base)
    return rtnval


def is_legacy_run(*, client: Any, run_id: str, aspects: Any,
                  metadata_translator: Any) -> bool:
    """
        Decide whether a run's resources still carry pre-1.4 names.

        A run is legacy when one of its domains (verified by the embedded
        ``codecraftai-run-id`` metadata, never by name alone) carries the
        legacy ``-<run_id[:8]>`` suffix.  Such a run keeps its legacy names
        for plan, apply, destroy and inventory (D42 P1), so existing runs
        neither duplicate nor orphan their resources.

        :param client: The libvirt interop client.
        :param run_id: The provisioning run id.
        :param aspects: Behaviour control for the interop client.
        :param metadata_translator: An ``LvMetadataTranslator``.

        :returns: True when the run uses legacy names.
    """
    legacy_suffix = run_suffix(run_id=run_id, legacy=True)
    current_suffix = run_suffix(run_id=run_id)
    for domain in client.domains.list_domains(aspects=aspects):
        name = domain.name
        if not name.endswith(legacy_suffix) or name.endswith(current_suffix):
            continue
        domain_xml = client.domains.get_domain_xml(name=name, aspects=aspects)
        embedded = metadata_translator.extract_run_id(domain_xml=domain_xml)
        if embedded == run_id:
            rtnval = True
            return rtnval
    rtnval = False
    return rtnval
