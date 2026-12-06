"""
    .. module:: rperrors
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Exception types raised by the RunPod workload provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai.provisioning.provisioningdestroyerror import (
    ProvisioningDestroyError
)


class RpValidationError(ValueError):
    """
        Raised when the RunPod workload provisioner refuses a spec at
        validate-time — for example a bucket / load-balancer / DNS / inter-pod
        interconnect resource RunPod cannot realise.
    """


class RpCapacityError(RuntimeError):
    """
        Raised when the requested GPU type + tier + region has no RunPod
        capacity.
    """


class ConfirmationRequiredError(RuntimeError):
    """
        Raised when a destroy / DELETE-bearing apply is invoked without
        ``aspects.confirm=True``.
    """


class RpDestroyIncompleteError(ProvisioningDestroyError):
    """
        Raised by destroy after it has attempted every delete when one or
        more of them failed; the message lists each resource left behind.
        A :class:`ProvisioningDestroyError` (D42 P3), so callers catch one
        type across venues.
    """


__all__ = ["RpValidationError", "RpCapacityError", "ConfirmationRequiredError",
           "RpDestroyIncompleteError"]
