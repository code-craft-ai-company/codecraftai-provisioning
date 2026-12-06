"""
    .. module:: llownership
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Decides which live Lambda Labs instances and clusters belong
        to a run: the run-scoped name, or a legacy name whose id the run's
        sidecar records (D42 P1). A bare name suffix is never trusted.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional, Set

from ccai.provisioning.venues.lambdalabs.llnaming import (
    instance_name_for, legacy_instance_name_for
)


class LlRunMatch:
    """
        One live Lambda Labs record matched to a run.

        :ivar record: The live instance / cluster record.
        :ivar spec_name: The neutral instance name (``None`` when matched by
            the sidecar alone, without a spec).
        :ivar venue_name: The record's venue-side name.
        :ivar legacy: ``True`` when matched through a legacy name.
    """

    def __init__(self, *, record: Any, spec_name: Optional[str],
                 legacy: bool) -> None:
        """
            Construct an LlRunMatch.

            :param record: The live record.
            :param spec_name: The neutral instance name, or ``None``.
            :param legacy: Whether the record carries a legacy name.
        """
        self.record = record
        self.spec_name = spec_name
        self.venue_name = record.name
        self.legacy = legacy
        return


def match_run_records(*, spec: Any, run_id: str, records: List[Any],
                      recorded_ids: Set[str]) -> List[LlRunMatch]:
    """
        Match live records (instances or clusters) to a run.

        A record is the run's when its name is the run-scoped name of a
        declared instance, when its name is that instance's legacy
        ``<name>-<run-id[:8]>`` name and the run's sidecar records its id,
        or (with no spec) when the sidecar records its id.

        :param spec: The :class:`LambdalabsSpec`, or ``None``.
        :param run_id: The provisioning run id.
        :param records: The live records.
        :param recorded_ids: Instance ids the run's sidecar recorded.

        :returns: The matched records.
    """
    matches: List[LlRunMatch] = []
    if spec is None:
        for record in records:
            if record.identifier in recorded_ids:
                matches.append(LlRunMatch(record=record, spec_name=None,
                                          legacy=False))
        rtnval = matches
        return rtnval

    by_name: Dict[str, List[Any]] = {}
    for record in records:
        by_name.setdefault(record.name, []).append(record)

    for inst in spec.instances:
        current = instance_name_for(spec_name=inst.name, run_id=run_id)
        for record in by_name.get(current, []):
            matches.append(LlRunMatch(record=record, spec_name=inst.name,
                                      legacy=False))
        legacy = legacy_instance_name_for(spec_name=inst.name, run_id=run_id)
        if legacy == current:
            continue
        for record in by_name.get(legacy, []):
            if record.identifier in recorded_ids:
                matches.append(LlRunMatch(record=record, spec_name=inst.name,
                                          legacy=True))

    rtnval = matches
    return rtnval


__all__ = ["LlRunMatch", "match_run_records"]
