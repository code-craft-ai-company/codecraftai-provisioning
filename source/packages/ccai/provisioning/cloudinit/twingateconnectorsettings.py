"""
    .. module:: twingateconnectorsettings
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: The three settings a Twingate Linux connector reads from
        ``/etc/twingate/connector.conf``.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import os
import re

from dataclasses import dataclass

from ccai.provisioning.cloudinit.cloudinitrenderererror import (
    CloudInitRendererError
)


# Connector tokens are JWT-shaped (base64url segments joined by dots, per the
# ConnectorTokens example at https://www.twingate.com/docs/api); the network
# is the tenant name (``acme``) or its URL (``https://acme.twingate.com``).
# Anything else (whitespace, quotes, ``$``, backticks, backslashes) is refused
# so a value can never change the meaning of the KEY=value file.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
_NETWORK_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


@dataclass(frozen=True)
class TwingateConnectorSettings:
    """
        Settings for one Twingate connector (MYT-588).

        Twingate documents ``/etc/twingate/connector.conf`` as holding three
        required settings: ``TWINGATE_NETWORK``, ``TWINGATE_ACCESS_TOKEN`` and
        ``TWINGATE_REFRESH_TOKEN``.  The network is the Twingate network
        (tenant) name; both tokens come from the Admin API's
        ``connectorGenerateTokens`` for the connector the run created (D80).

        :param network: Twingate network name (``<network>.twingate.com``).
        :param access_token: Connector access token.
        :param refresh_token: Connector refresh token.
    """
    network: str
    access_token: str
    refresh_token: str

    def __repr__(self) -> str:
        """
            Never let a token into a log line or an exception message.
        """
        rtnval = ("TwingateConnectorSettings(network={!r}, access_token='***', "
                  "refresh_token='***')").format(self.network)
        return rtnval

    def render_connector_conf(self) -> str:
        """
            Render the ``KEY=value`` lines of ``connector.conf``.

            :returns: The file content.

            :raises: CloudInitRendererError when a value is empty or would
                     break the line format.
        """
        values = (("TWINGATE_NETWORK", self.network, _NETWORK_RE),
                  ("TWINGATE_ACCESS_TOKEN", self.access_token, _TOKEN_RE),
                  ("TWINGATE_REFRESH_TOKEN", self.refresh_token, _TOKEN_RE))
        bad = []
        for key, value, pattern in values:
            if value is None or len(value) == 0:
                bad.append(key)
            elif pattern.match(value) is None:
                bad.append(key)
        if len(bad) > 0:
            err_msg_lines = ["Twingate connector settings are missing or "
                             "malformed."]
            err_msg_lines.append("SETTINGS: {}".format(", ".join(bad)))
            err_msg = os.linesep.join(err_msg_lines)
            raise CloudInitRendererError(err_msg)
        lines = ["{}={}".format(key, value) for key, value, _ in values]
        rtnval = "\n".join(lines) + "\n"
        return rtnval
