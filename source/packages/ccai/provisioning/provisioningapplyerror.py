"""
    .. module:: provisioningapplyerror
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Raised when a venue reports apply errors.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional


class ProvisioningApplyError(RuntimeError):
    """
        Raised after the apply stages when one or more venues reported
        errors (resources that were not created).  The engine persists the
        partial state and marks the run FAILED before raising.

        :ivar errors: Map of venue name to that venue's error records.
    """

    def __init__(self, message: str,
                 errors: Optional[Dict[str, List[Any]]] = None) -> None:
        """
            Construct a ProvisioningApplyError.

            :param message: The multi-line error message.
            :param errors: Map of venue name to its error records.
        """
        super().__init__(message)
        self.errors: Dict[str, List[Any]] = (
            errors if errors is not None else {}
        )
        return
