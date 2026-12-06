"""
    .. module:: sshkeymanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: DigitalOcean account-scoped SSH key manager.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import base64
import hashlib

from typing import Any, Dict, List, Optional

from ccai.provisioning.model.cloud.cloudkeypair import CloudKeyPair
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.digitalocean.doclient import (
    DigitalOceanClient
)


def _fingerprint(*, public_key_material: str) -> str:
    """
        Compute the MD5 fingerprint of an OpenSSH public key.

        :param public_key_material: The ``ssh-rsa AAAA... comment`` string.

        :returns: The colon-separated MD5 fingerprint, or empty on failure.
    """
    parts = public_key_material.split()
    if len(parts) < 2:
        rtnval = ""
        return rtnval
    try:
        raw = base64.b64decode(parts[1])
    except Exception:
        rtnval = ""
        return rtnval
    digest = hashlib.md5(raw).hexdigest()
    pairs = [digest[i:i + 2] for i in range(0, len(digest), 2)]
    rtnval = ":".join(pairs)
    return rtnval



from ccai.provisioning.venues.digitalocean.dopagination import (
    collect_all_pages
)
from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.runscope import (
    raise_foreign_resource_conflict, run_scoped_name
)


#: Prefix of every key name this venue registers.
SSH_KEY_NAME_PREFIX = "codecraftai-"
_SSH_KEY_NAME_MAX = 255


def _key_body(*, public_key_material: str) -> str:
    """
        Return the ``<type> <base64>`` part of an OpenSSH public key (the
        comment is not part of the key).

        :param public_key_material: The OpenSSH public key line.

        :returns: The normalised key text.
    """
    parts = (public_key_material or "").split()
    rtnval = " ".join(parts[:2])
    return rtnval

class SshKeyManager:
    """
        Manager for DigitalOcean account-scoped SSH keys.

        SSH keys are not taggable on DigitalOcean; they are deduped by
        fingerprint.  An existing key with a matching fingerprint is reused.
    """

    KIND: str = "keypair"

    def __init__(self, *, client: DigitalOceanClient) -> None:
        """
            Construct an SshKeyManager.

            :param client: DigitalOceanClient.
        """
        self._client: DigitalOceanClient = client
        return

    def _all_keys(self) -> List[Dict[str, Any]]:
        """
            List every SSH key on the account.

            :returns: A list of SSH key dicts.
        """
        rtnval = collect_all_pages(
            list_fn=self._client.ssh_keys.list, data_key="ssh_keys",
        )
        return rtnval

    @staticmethod
    def key_name(*, run_id: str, name: str) -> str:
        """
            Return the run-scoped DigitalOcean key name of a keypair
            (MYT-412, D42 P2).

            :param run_id: Run identifier.
            :param name: Neutral keypair name.

            :returns: ``codecraftai-<name>-<run token>``.
        """
        rtnval = run_scoped_name(base=SSH_KEY_NAME_PREFIX + name,
                                 run_id=run_id, max_length=_SSH_KEY_NAME_MAX)
        return rtnval

    @staticmethod
    def _same_material(*, key: Dict[str, Any], desired: CloudKeyPair) -> bool:
        """
            Report whether an account key holds the desired key material.

            :param key: The DigitalOcean key dict.
            :param desired: The desired CloudKeyPair.

            :returns: True when the public key (or its fingerprint) matches.
        """
        existing_body = _key_body(
            public_key_material=key.get("public_key", "") or "")
        desired_body = _key_body(
            public_key_material=desired.public_key_material)
        if len(existing_body) > 0:
            rtnval = existing_body == desired_body
            return rtnval
        fingerprint = _fingerprint(
            public_key_material=desired.public_key_material)
        rtnval = len(fingerprint) > 0 \
            and key.get("fingerprint", "") == fingerprint
        return rtnval

    def find(self, *, run_id: str, name: str,
             desired: Optional[CloudKeyPair] = None
             ) -> Optional[Dict[str, Any]]:
        """
            Find the account key the run uses for a keypair: the run's own
            key (run-scoped name), or, since DigitalOcean refuses the same
            public key twice, an account key holding the same material
            (used, never deleted by this run).

            :param run_id: Run identifier.
            :param name: Neutral keypair name.
            :param desired: The desired CloudKeyPair (material comparison).

            :returns: The key dict, or None.

            :raises: ProvisioningOwnershipError when the run's key name holds
                other key material.
        """
        wanted = self.key_name(run_id=run_id, name=name)
        same_material: Optional[Dict[str, Any]] = None
        for key in self._all_keys():
            if key.get("name", "") == wanted:
                if desired is not None and not self._same_material(
                        key=key, desired=desired):
                    raise_foreign_resource_conflict(
                        kind="keypair", name=wanted, marker=None,
                        run_id=run_id, venue_name="digitalocean")
                rtnval: Optional[Dict[str, Any]] = key
                return rtnval
            if desired is not None and same_material is None \
                    and self._same_material(key=key, desired=desired):
                same_material = key
        rtnval = same_material
        return rtnval

    def ensure(self, *, desired: CloudKeyPair, run_id: str,
               aspects: Any = None) -> ProvisionedResource:
        """
            Register the run's key, or reuse an account key with the same
            material.

            :param desired: Desired CloudKeyPair.
            :param run_id: Run identifier.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the key.
        """
        existing = self.find(run_id=run_id, name=desired.name,
                             desired=desired)
        if existing is None:
            body: Dict[str, Any] = {
                "name": self.key_name(run_id=run_id, name=desired.name),
                "public_key": desired.public_key_material,
            }
            created = self._client.ssh_keys.create(body=body)
            existing = created.get("ssh_key", {})
        attributes: Dict[str, Any] = {}
        attributes["ssh_key_id"] = existing.get("id", "")
        attributes["fingerprint"] = existing.get("fingerprint", "")
        attributes["do_key_name"] = existing.get("name", "")
        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name,
            venue_id=str(existing.get("id", "")),
            attributes=attributes, tags={},
        )
        return rtnval

    def destroy(self, *, run_id: str, names: List[str],
                aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Delete the keys this run registered (run-scoped names only; a
            reused account key or another run's key is never deleted).

            :param run_id: Run identifier.
            :param names: Neutral keypair names from the spec.
            :param aspects: Aspects.
            :param sweep: Optional DestroySweep collecting failures.

            :returns: List of deleted key ids.
        """
        own_sweep = sweep is None
        if sweep is None:
            sweep = DestroySweep(venue_name="digitalocean")
        wanted = set(self.key_name(run_id=run_id, name=name)
                     for name in names)
        deleted: List[str] = []
        for key in self._all_keys():
            if key.get("name", "") not in wanted:
                continue
            ssh_key_id = key.get("id", "")

            def _delete(key_id: Any = ssh_key_id) -> None:
                self._client.ssh_keys.delete(ssh_key_id=key_id)
                deleted.append(str(key_id))
                return

            sweep.run(step="ssh key {}".format(ssh_key_id), func=_delete)
        if own_sweep is True:
            sweep.raise_if_failed()
        rtnval = deleted
        return rtnval
