"""
    .. module:: pvecloudinitrenderer
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: PveCloudInitRenderer — renders a VM's cloud-init user-data
               into a NoCloud seed ISO (D42: the ISO is uploaded as ``iso``
               content; the snippet route is not supported by Proxmox).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib

from typing import List, Optional

import yaml

from ccai.provisioning.cloudinit.bootstraprenderer import (
    render_instance_cloud_init
)
from ccai.provisioning.cloudinit.cloudinitmerge import merge_cloud_init_fragments
from ccai.provisioning.cloudinit.nocloudisobuilder import build_nocloud_iso
from ccai.provisioning.model.cloud.cloudinstance import CloudInstance
from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair


class PveCloudInitSeed:
    """
        A rendered NoCloud seed for one VM.

        Carries the ``#cloud-config`` user-data, the NoCloud meta-data and
        the ``cidata`` ISO image built from them, plus the SHA256 digest of
        the image.
    """

    def __init__(self, *, user_data: str, meta_data: str,
                 iso_image: bytes) -> None:
        """
            Construct a PveCloudInitSeed.

            :param user_data: The rendered ``#cloud-config`` body.
            :param meta_data: The NoCloud meta-data document.
            :param iso_image: The ``cidata`` ISO image.
        """
        self.user_data: str = user_data
        self.meta_data: str = meta_data
        self.iso_image: bytes = iso_image
        self.digest: str = hashlib.sha256(iso_image).hexdigest()
        return


class PveCloudInitRenderer:
    """
        Renders the per-VM cloud-init user-data and packs it into a NoCloud
        seed ISO.

        When the instance carries a ``vpn_join`` spec the body is produced
        by the shared bootstrap composer; SSH keypairs are merged into
        ``ssh_authorized_keys`` either way.  Rendering does no remote I/O,
        so the venue renders before it clones and a rendering failure
        leaves nothing behind.
    """

    def render_seed(self, *, instance: CloudInstance,
                    keypairs: List[CloudKeyPair], rendered_hostname: str,
                    authkey: str) -> Optional[PveCloudInitSeed]:
        """
            Render the VM's NoCloud seed.

            :param instance: The neutral :class:`CloudInstance`.
            :param keypairs: The spec keypairs to inject as authorized
                SSH keys.
            :param rendered_hostname: The per-VM hostname (also the NoCloud
                instance-id).
            :param authkey: The minted VPN auth key (or connector token).

            :returns: A :class:`PveCloudInitSeed`, or ``None`` when the
                instance needs no cloud-init.
        """
        body = self.render_body(instance=instance, keypairs=keypairs,
                                rendered_hostname=rendered_hostname,
                                authkey=authkey)
        if body is None:
            rtnval: Optional[PveCloudInitSeed] = None
            return rtnval

        meta_data = yaml.safe_dump({"instance-id": rendered_hostname,
                                    "local-hostname": rendered_hostname},
                                   default_flow_style=False, sort_keys=True)
        iso_image = build_nocloud_iso(user_data=body, meta_data=meta_data)
        rtnval = PveCloudInitSeed(user_data=body, meta_data=meta_data,
                                  iso_image=iso_image)
        return rtnval

    @staticmethod
    def render_body(*, instance: CloudInstance,
                    keypairs: List[CloudKeyPair],
                    rendered_hostname: str,
                    authkey: str) -> Optional[str]:
        """
            Render the ``#cloud-config`` body for an instance.

            :param instance: The neutral :class:`CloudInstance`.
            :param keypairs: The spec keypairs to inject.
            :param rendered_hostname: The per-VM hostname.
            :param authkey: The minted VPN auth key (or connector token).

            :returns: The rendered ``#cloud-config`` string, or ``None``
                when the instance needs no cloud-init snippet.
        """
        ssh_keys: List[str] = []
        for keypair in keypairs:
            if keypair.name == instance.keypair:
                ssh_keys.append(keypair.public_key_material)

        document: dict = {}
        if len(ssh_keys) > 0:
            document["ssh_authorized_keys"] = ssh_keys
        document["hostname"] = rendered_hostname

        # The shared composer folds VPN join, Python environments and the
        # raw user_data_script (as a trailing ``sh -c`` runcmd entry) into
        # one fragment.  It returns None when only a raw script is
        # declared, in which case the script is appended here as before.
        fragment = render_instance_cloud_init(
            instance=instance, authkey=authkey,
            rendered_hostname=rendered_hostname,
        )
        if fragment is not None:
            document = merge_cloud_init_fragments(document, fragment)

        has_user_payload = False
        if len(ssh_keys) > 0:
            has_user_payload = True
        if fragment is not None:
            has_user_payload = True
        if instance.user_data_script is not None:
            if len(instance.user_data_script) > 0:
                has_user_payload = True

        if has_user_payload is not True:
            rtnval: Optional[str] = None
            return rtnval

        if fragment is None and instance.user_data_script is not None:
            if len(instance.user_data_script) > 0:
                document["runcmd"] = document.get("runcmd", [])
                document["runcmd"].append(
                    ["bash", "-c", instance.user_data_script]
                )

        body = yaml.safe_dump(document, default_flow_style=False,
                              sort_keys=True)
        rtnval = "#cloud-config\n" + body
        return rtnval
