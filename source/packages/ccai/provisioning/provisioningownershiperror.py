"""
    .. module:: provisioningownershiperror
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Raised when a venue resource carrying this run's name belongs
        to another owner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


class ProvisioningOwnershipError(RuntimeError):
    """
        Raised when apply finds a same-named resource whose ownership marker
        names another run or owner.  Such a resource is never adopted,
        modified or deleted.
    """
