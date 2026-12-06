"""
    .. module:: destroysweep
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared "sweep everything, then raise" helper for destroy
        (D42 P3).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    Destroy must not stop at the first failed delete (that leaves every
    later resource behind) and must not swallow failures either (the run
    would be marked destroyed while resources are still billed).  A
    :class:`DestroySweep` runs each step, records an ``Exception`` raised by
    a step, carries on with the remaining steps and finally raises one
    :class:`ProvisioningDestroyError` listing every failure.

    ``ConfigurationError`` and ``SemanticError`` derive from
    ``BaseException`` and are never caught here: they end the sweep at once.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging
import os

from typing import Any, Callable, List, Optional, Tuple

from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)


logger = logging.getLogger(__name__)


class DestroySweep:
    """
        Collects destroy-step failures and raises them together.

        Usage::

            sweep = DestroySweep(venue_name=self._venue.name)
            sweep.run(step="instances", func=lambda: mgr.destroy(...))
            sweep.run(step="volumes", func=lambda: vol_mgr.destroy(...))
            sweep.raise_if_failed()
    """

    def __init__(self, *, venue_name: str) -> None:
        """
            Construct a DestroySweep.

            :param venue_name: Venue name used in the final error message.
        """
        self._venue_name: str = venue_name
        self._failures: List[Tuple[str, BaseException]] = []
        return

    @property
    def failures(self) -> List[Tuple[str, BaseException]]:
        """
            The ``(step, exception)`` pairs collected so far.

            :returns: A copy of the failure list.
        """
        rtnval = list(self._failures)
        return rtnval

    def run(self, *, step: str, func: Callable[[], Any]) -> Optional[Any]:
        """
            Run one destroy step, recording an ``Exception`` it raises.

            :param step: Short step label (``instances``, ``vpc vpc-123``).
            :param func: Zero-argument callable performing the step.

            :returns: The step's return value, or None when it failed.
        """
        try:
            rtnval = func()
        # D42 P3: destroy sweeps every step and raises the collected failures
        # at the end (raise_if_failed).  ConfigurationError / SemanticError
        # derive from BaseException and pass through untouched.
        except Exception as xcpt:
            self.record(step=step, error=xcpt)
            rtnval = None
        return rtnval

    def attempt(self, *, step: str, func: Callable[[], Any]) -> bool:
        """
            Run one destroy step like :meth:`run` and report whether it
            succeeded (a step may legitimately return None).

            :param step: Short step label.
            :param func: Zero-argument callable performing the step.

            :returns: True when the step raised nothing.
        """
        before = len(self._failures)
        self.run(step=step, func=func)
        rtnval = len(self._failures) == before
        return rtnval

    def record(self, *, step: str, error: BaseException) -> None:
        """
            Record a failure observed by the caller.

            :param step: Short step label.
            :param error: The exception.
        """
        logger.warning("Destroy step failed on venue=%s step=%s: %s",
                       self._venue_name, step, error)
        self._failures.append((step, error))
        return

    def extend(self, *, failures: List[Tuple[str, BaseException]]) -> None:
        """
            Merge failures collected by another sweep.

            :param failures: ``(step, exception)`` pairs.
        """
        for step, error in failures:
            self._failures.append((step, error))
        return

    def raise_if_failed(self) -> None:
        """
            Raise one ProvisioningDestroyError when any step failed.

            :raises: ProvisioningDestroyError
        """
        if len(self._failures) == 0:
            return
        err_msg_lines = ["Destroy left resources behind; every step was "
                         "attempted."]
        err_msg_lines.append("VENUE: {}".format(self._venue_name))
        err_msg_lines.append("FAILURES:")
        for step, error in self._failures:
            err_msg_lines.append("    {}: {}: {}".format(
                step, type(error).__name__, error))
        err_msg = os.linesep.join(err_msg_lines)
        raise ProvisioningDestroyError(err_msg, failures=list(self._failures))


__all__ = ["DestroySweep"]
