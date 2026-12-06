"""
    .. module:: vpnauthkeys
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Shared just-in-time VPN auth-key minting for the venue
        provisioners (MYT-076 / MYT-081).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The venues used to read a ``minted_authkey`` attribute that the
    ``IVPNControlPlane`` protocol does not have, so every real control plane
    produced a ``PLACEHOLDER`` key in the instance bootstrap.  The helpers
    here call the protocol's ``mint_authkey`` once per VPN-joined instance
    and raise when no key can be obtained; there is no placeholder fallback.

    Twingate has no key-mint flow (D42 MYT-076/588): its connector tokens come
    from the credential store through a credential reference on the join
    spec.  Until ``VPNJoinSpec`` carries that reference and the network name,
    Twingate joins fail validation (see
    :func:`ccai.provisioning.venues.venuevalidation.vpn_join_errors`) and
    :func:`mint_vpn_authkey` refuses them.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os

from typing import Any, Dict, Iterable, Optional

from ccai.errors.exceptions import ConfigurationError
from ccai.interfaces.schemasemanticerror import SchemaSemanticError


DEFAULT_AUTHKEY_TTL_SECONDS: int = 3600


def mint_vpn_authkey(*, instance: Any, vpn_control_plane: Any, aspects: Any,
                     ttl_seconds: int = DEFAULT_AUTHKEY_TTL_SECONDS
                     ) -> Optional[str]:
    """
        Mint a single-use auth key for one VPN-joined instance.

        :param instance: A CloudInstance (anything with ``name`` and
                         ``vpn_join``).
        :param vpn_control_plane: The ``IVPNControlPlane`` implementation, or
                                  None.
        :param aspects: Aspects passed through to ``mint_authkey``.
        :param ttl_seconds: Requested key lifetime.

        :returns: The minted key, or None when the instance has no vpn_join.

        :raises: ConfigurationError when a vpn_join is declared but no control
                 plane is configured, or the join is a Twingate connector
                 (no mint flow); SchemaSemanticError when the control plane
                 does not implement ``mint_authkey``; RuntimeError when the
                 control plane returns no key.
    """
    vpn_join = getattr(instance, "vpn_join", None)
    if vpn_join is None:
        rtnval: Optional[str] = None
        return rtnval

    instance_name = getattr(instance, "name", "<unnamed>")

    if vpn_join.provider == "twingate":
        err_msg_lines = ["Twingate connectors are not minted: their tokens "
                         "come from the credential store through the join "
                         "spec's connector credential reference, which "
                         "VPNJoinSpec does not carry yet."]
        err_msg_lines.append("INSTANCE: {}".format(instance_name))
        err_msg = os.linesep.join(err_msg_lines)
        raise ConfigurationError(err_msg)

    if vpn_control_plane is None:
        err_msg_lines = ["An instance declares vpn_join but the venue has no "
                         "vpn_control_plane to mint its auth key."]
        err_msg_lines.append("INSTANCE: {}".format(instance_name))
        err_msg_lines.append("PROVIDER: {}".format(vpn_join.provider))
        err_msg = os.linesep.join(err_msg_lines)
        raise ConfigurationError(err_msg)

    mint = getattr(vpn_control_plane, "mint_authkey", None)
    if mint is None or not callable(mint):
        err_msg_lines = ["vpn_control_plane does not implement "
                         "IVPNControlPlane.mint_authkey."]
        err_msg_lines.append("TYPE: {}".format(type(vpn_control_plane).__name__))
        err_msg = os.linesep.join(err_msg_lines)
        raise SchemaSemanticError(err_msg)

    tags = list(vpn_join.advertise_tags) if vpn_join.advertise_tags else []
    authkey = mint(reusable=False, ephemeral=bool(vpn_join.ephemeral),
                   tags=tags, ttl_seconds=ttl_seconds, aspects=aspects)

    if authkey is None or len(str(authkey)) == 0:
        err_msg_lines = ["The VPN control plane returned no auth key."]
        err_msg_lines.append("INSTANCE: {}".format(instance_name))
        err_msg = os.linesep.join(err_msg_lines)
        raise RuntimeError(err_msg)

    rtnval = str(authkey)
    return rtnval


def mint_vpn_authkeys(*, instances: Iterable[Any], vpn_control_plane: Any,
                      aspects: Any,
                      ttl_seconds: int = DEFAULT_AUTHKEY_TTL_SECONDS
                      ) -> Dict[str, str]:
    """
        Mint one auth key per VPN-joined instance.

        :param instances: CloudInstance objects.
        :param vpn_control_plane: The ``IVPNControlPlane`` implementation.
        :param aspects: Aspects passed through to ``mint_authkey``.
        :param ttl_seconds: Requested key lifetime.

        :returns: Map of instance name to minted key (instances without a
                  vpn_join are absent).

        :raises: see :func:`mint_vpn_authkey`.
    """
    rtnval: Dict[str, str] = {}
    for instance in instances:
        authkey = mint_vpn_authkey(instance=instance,
                                   vpn_control_plane=vpn_control_plane,
                                   aspects=aspects, ttl_seconds=ttl_seconds)
        if authkey is not None:
            rtnval[instance.name] = authkey
    return rtnval


__all__ = [
    "DEFAULT_AUTHKEY_TTL_SECONDS",
    "mint_vpn_authkey",
    "mint_vpn_authkeys",
]
