"""
    .. module:: _vpncontrolplanedouble
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: A protocol-conformant IVPNControlPlane test double shared by
        the venue tests (MYT-076 / MYT-081).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The venue tests used doubles carrying a ``minted_authkey`` attribute that
    the ``IVPNControlPlane`` protocol does not have.  The venues now mint
    through ``mint_authkey``, so the doubles implement the real protocol.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai.interfaces.ivpncontrolplane import VPNDeviceRecord


class RecordingVPNControlPlane:
    """
        IVPNControlPlane double recording mint and delete calls.
    """

    def __init__(self, *, authkey_prefix: str = "tskey-test") -> None:
        """
            Construct the double.

            :param authkey_prefix: Prefix of the keys handed out; each mint
                                   returns ``<prefix>-<n>``.
        """
        self.authkey_prefix: str = authkey_prefix
        self.mint_calls: List[Dict[str, Any]] = []
        self.deleted_ids: List[str] = []
        self.devices: List[VPNDeviceRecord] = []
        return

    def mint_authkey(self, *, reusable: bool, ephemeral: bool,
                     tags: List[str], ttl_seconds: int, aspects: Any) -> str:
        """
            Record the mint request and return a fresh key.
        """
        self.mint_calls.append({"reusable": reusable, "ephemeral": ephemeral,
                                "tags": list(tags),
                                "ttl_seconds": ttl_seconds})
        rtnval = "{}-{}".format(self.authkey_prefix, len(self.mint_calls))
        return rtnval

    def list_devices(self, *, aspects: Any) -> List[VPNDeviceRecord]:
        """
            Return the configured device records.
        """
        rtnval = list(self.devices)
        return rtnval

    def delete_device(self, *, device_id: str, aspects: Any) -> None:
        """
            Record the deletion.
        """
        self.deleted_ids.append(device_id)
        return

    def apply_acl(self, *, acl_doc: dict, aspects: Any) -> None:
        """
            Accept and ignore an ACL document.
        """
        return
