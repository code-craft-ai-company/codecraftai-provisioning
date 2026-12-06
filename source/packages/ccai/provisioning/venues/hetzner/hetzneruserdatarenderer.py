"""
    .. module:: hetzneruserdatarenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Renderer producing Hetzner Server ``user_data`` payloads,
               including VPN-join cloud-init bootstrap.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, Optional

from ccai.provisioning.cloudinit.bootstraprenderer import (
    render_instance_user_data
)
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.vpn.hostnametemplate import render_hostname


class HetznerUserDataRenderer:
    """
        Renderer producing the ``user_data`` string handed to
        ``client.servers.create``.

        When a CloudInstance carries a ``vpn_join`` spec, the renderer uses
        the shared :func:`render_instance_user_data` helper to build the cloud-init
        ``write_files`` / ``runcmd`` fragment and merges it with any raw
        ``user_data_script`` declared on the instance.
    """

    @classmethod
    def render_join_hostname(cls, *, instance: CloudInstance, index: int,
                             run_id: str) -> str:
        """
            Render the VPN join hostname of an instance from its
            ``vpn_join.hostname_template``.

            Documented template tokens: ``{name}`` (the instance name),
            ``{instance_name}`` (alias of ``{name}``), ``{index}`` (the
            instance's position in the spec) and ``{run_id}``.  The same
            rendering is used at apply (cloud-init) and at destroy (VPN
            device de-registration by hostname).

            :param instance: The neutral CloudInstance (with ``vpn_join``).
            :param index: The instance's position in ``spec.instances``.
            :param run_id: The provisioning run identifier.

            :returns: The rendered, DNS-normalised hostname.

            :raises: SchemaSemanticError on an unknown token or bad output.
        """
        context: Dict[str, Any] = {"name": instance.name,
                                   "instance_name": instance.name,
                                   "index": index, "run_id": run_id}
        rtnval = render_hostname(
            template=instance.vpn_join.hostname_template, context=context)
        return rtnval

    @classmethod
    def render(cls, *, instance: CloudInstance,
               authkey: Optional[str] = None,
               rendered_hostname: Optional[str] = None
               ) -> Optional[str]:
        """
            Render the ``user_data`` payload for a Hetzner Server.

            :param instance: The neutral CloudInstance.
            :param authkey: Minted VPN auth-key (required when vpn_join set).
            :param rendered_hostname: Hostname rendered from the join spec
                                      template (defaults to instance name).

            :returns: A cloud-config ``user_data`` string, or None when the
                      instance declares no bootstrap content.
        """
        # The shared composer folds VPN join, Python environments and the
        # raw user_data_script (as a trailing runcmd entry) into one
        # document; a raw script alone passes through verbatim.
        rtnval = render_instance_user_data(
            instance=instance, authkey=authkey,
            rendered_hostname=rendered_hostname,
        )
        return rtnval
