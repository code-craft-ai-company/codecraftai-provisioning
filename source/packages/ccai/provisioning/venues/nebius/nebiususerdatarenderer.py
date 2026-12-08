"""
    .. module:: nebiususerdatarenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Renderer placing a VPN-join cloud-init payload into a Nebius
        instance's metadata user-data slot.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, Optional

import yaml

from ccai.provisioning.cloudinit.bootstraprenderer import (
    CLOUD_CONFIG_HEADER, render_instance_cloud_init, render_instance_user_data
)
from ccai.provisioning.cloudinit.cloudinitmerge import (
    merge_cloud_init_fragments
)
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.vpn.hostnametemplate import render_hostname
from ccai.provisioning.venues.nebius.nebiuserrors import (
    NebiusValidationError
)
from ccai.provisioning.venues.nebius.nebiuspreflight import is_cloud_config


# Where a raw user-data script with a shebang is written when it has to be
# carried inside a cloud-config document (root-only, run once by runcmd).
RAW_SCRIPT_PATH = "/usr/local/sbin/codecraftai-user-data"


def _dump(*, fragment: Dict[str, Any]) -> str:
    """
        Serialise a cloud-init dict as a ``#cloud-config`` document.

        :param fragment: The cloud-init dict.

        :returns: The document.
    """
    body = yaml.safe_dump(fragment, default_flow_style=False,
                          sort_keys=False)
    rtnval = "{}\n{}".format(CLOUD_CONFIG_HEADER, body)
    return rtnval


def _raw_script_fragment(*, raw: str) -> Dict[str, Any]:
    """
        Carry a raw (non-cloud-config) user-data script in cloud-config.

        A script with a shebang is written to :data:`RAW_SCRIPT_PATH` and run
        by ``runcmd`` (so its interpreter is honoured); any other script runs
        as ``sh -c``, as the shared composer does.

        :param raw: The script.

        :returns: The cloud-init fragment.
    """
    if raw.startswith("#!"):
        rtnval: Dict[str, Any] = {
            "write_files": [{"path": RAW_SCRIPT_PATH, "permissions": "0700",
                             "owner": "root:root", "content": raw}],
            "runcmd": [[RAW_SCRIPT_PATH]],
        }
        return rtnval
    rtnval = {"runcmd": [["sh", "-c", raw]]}
    return rtnval


class NebiusUserDataRenderer:
    """
        Renderer for the Nebius instance cloud-init user data
        (``InstanceSpec.cloud_init_user_data``, sent by the client from
        ``NebiusVmSpec.metadata["user-data"]``).

        When an instance carries a ``vpn_join`` spec, the M6
        :func:`render_instance_user_data` helper produces the cloud-init dict; this
        renderer serialises it to a ``#cloud-config`` document and returns it
        for placement into the Nebius launch metadata.

        Nebius has no SSH-key service: the client adds the run's key to the
        user data as ``ssh_authorized_keys``, which works only on a
        ``#cloud-config`` document.  With ``ensure_cloud_config=True`` a raw
        script is therefore wrapped into cloud-config instead of being sent
        verbatim.  Shared-filesystem mounts are merged in as an extra
        fragment.
    """

    def render(self, *, instance: CloudInstance, authkey: str,
               mounts_fragment: Optional[Dict[str, Any]] = None,
               ensure_cloud_config: bool = False) -> Optional[str]:
        """
            Render the user-data document for an instance.

            :param instance: The :class:`CloudInstance` being launched.
            :param authkey: The minted VPN auth key / connector token.
            :param mounts_fragment: Optional cloud-init fragment mounting the
                instance's shared filesystems.
            :param ensure_cloud_config: Return a ``#cloud-config`` document
                even when the instance declares only a raw script (needed when
                SSH keys are added to the user data).

            :returns: A ``#cloud-config`` document string, the raw script
                verbatim (when it is the only content and nothing forces
                cloud-config), or ``None`` when there is no content.

            :raises: NebiusValidationError when shared-filesystem mounts must
                be merged into a cloud-config script that is not a mapping.
        """
        rendered_hostname: Optional[str] = None
        if instance.vpn_join is not None:
            context: Dict[str, Any] = {"instance_name": instance.name}
            rendered_hostname = render_hostname(
                template=instance.vpn_join.hostname_template, context=context,
            )

        if mounts_fragment is None and ensure_cloud_config is False:
            # The shared composer folds VPN join, Python environments and
            # the raw user_data_script into one document; a raw script alone
            # passes through verbatim.
            rtnval = render_instance_user_data(
                instance=instance, authkey=authkey,
                rendered_hostname=rendered_hostname,
            )
            return rtnval

        managed = render_instance_cloud_init(
            instance=instance, authkey=authkey,
            rendered_hostname=rendered_hostname,
        )
        if managed is not None:
            rtnval = _dump(fragment=merge_cloud_init_fragments(
                managed, mounts_fragment))
            return rtnval

        raw = instance.user_data_script
        if raw is None or len(raw) == 0:
            if mounts_fragment is None:
                rtnval: Optional[str] = None
                return rtnval
            rtnval = _dump(fragment=mounts_fragment)
            return rtnval

        if is_cloud_config(document=raw):
            if mounts_fragment is None:
                rtnval = raw
                return rtnval
            parsed = yaml.safe_load(raw)
            if not isinstance(parsed, dict):
                err_msg_lines = [
                    "Shared-filesystem mounts cannot be added to the "
                    "instance's cloud-config user data."
                ]
                err_msg_lines.append("INSTANCE: {}".format(instance.name))
                err_msg_lines.append("CAUSE: the document is not a YAML "
                                     "mapping.")
                raise NebiusValidationError("\n".join(err_msg_lines))
            rtnval = _dump(fragment=merge_cloud_init_fragments(
                parsed, mounts_fragment))
            return rtnval

        rtnval = _dump(fragment=merge_cloud_init_fragments(
            mounts_fragment, _raw_script_fragment(raw=raw)))
        return rtnval
