"""
    .. module:: provisioningdestroyerror
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Raised when destroy could not remove every resource.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import List, Optional, Tuple


class ProvisioningDestroyError(RuntimeError):
    """
        Raised at the end of a destroy sweep when one or more deletes failed
        (D42 P3).  Destroy attempts every step first and raises once with
        all failures; the run is not marked destroyed.

        :ivar failures: List of ``(step, exception)`` pairs.
    """

    def __init__(self, message: str,
                 failures: Optional[List[Tuple[str, BaseException]]] = None
                 ) -> None:
        """
            Construct a ProvisioningDestroyError.

            :param message: The multi-line error message.
            :param failures: The ``(step, exception)`` pairs collected.
        """
        super().__init__(message)
        self.failures: List[Tuple[str, BaseException]] = (
            failures if failures is not None else []
        )
        return
