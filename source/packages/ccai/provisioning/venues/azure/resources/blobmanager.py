"""
    .. module:: blobmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Azure Blob storage manager (Storage Account + Blob Container).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import hashlib

from typing import Any, Dict, List, Optional, Tuple

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.model.cloud.cloudobjectbucket import (
    CloudObjectBucket
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.azure.azureidempotency import (
    belongs_to_run, get_or_none, matches_run_and_name, tag_dict_from_azure
)
from ccai.provisioning.venues.azure.azuretagging import RUN_ID_TAG_KEY
from ccai.provisioning.venues.runscope import (
    raise_foreign_resource_conflict
)
from ccai.provisioning.venues.azure.azuresessionfactory import (
    AzureSessionFactory
)
from ccai.provisioning.venues.azure.azuretagging import (
    azure_tags_for, from_azure
)
from ccai.provisioning.venues.azure.azuretask import resolve_poller


# Azure storage account names: 3..24 lowercase letters and digits,
# globally unique.
_ACCOUNT_PREFIX: str = "ccai"
_ACCOUNT_HASH_LENGTH: int = 20


def storage_account_name(*, run_id: str, name: str) -> str:
    """
        Build the storage account name for one bucket of a run (MYT-405).

        ``ccai`` + 20 hex characters of sha256(run_id, name): distinct per
        bucket and per run, always 24 characters, never truncated into a
        collision.

        :param run_id: Run identifier.
        :param name: Neutral bucket name.

        :returns: The storage account name.
    """
    digest = hashlib.sha256(
        "{}\n{}".format(run_id, name).encode("utf-8")).hexdigest()
    rtnval = "{}{}".format(_ACCOUNT_PREFIX, digest[:_ACCOUNT_HASH_LENGTH])
    return rtnval


def legacy_storage_account_name(*, run_id: str, name: str) -> str:
    """
        The pre-MYT-405 account name (``amj`` + run id + name, sanitised and
        truncated to 24 characters).  Still matched for existing runs when
        the account's run-id and name tags match (D42 P1).

        :param run_id: Run identifier.
        :param name: Neutral bucket name.

        :returns: The legacy storage account name.
    """
    raw = "amj{}{}".format(run_id, name)
    sanitized = "".join(ch for ch in raw.lower() if ch.isalnum())
    rtnval = sanitized[:24]
    return rtnval


from ccai.restclient.azure.azurearmerror import ResourceNotFoundError
from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger

logger = getEnhancedLogger()

class BlobManager:
    """
        Manager for Azure Blob storage.

        A neutral :class:`CloudObjectBucket` maps to a Storage Account that
        hosts a single Blob Container.  The Storage Account carries the
        venue owner/run/name tags; the container inherits ownership from it.
    """

    KIND: str = "bucket"

    def __init__(self, *, session_factory: AzureSessionFactory) -> None:
        """
            Construct a BlobManager.

            :param session_factory: AzureSessionFactory.
        """
        self._session_factory: AzureSessionFactory = session_factory
        return

    def _storage(self) -> Any:
        """
            Return the StorageManagementClient.

            :returns: A StorageManagementClient.
        """
        rtnval = self._session_factory.storage_client()
        return rtnval

    def find(self, *, resource_group: str,
             account_name: str) -> Optional[Any]:
        """
            Find an existing storage account by name.

            :param resource_group: ResourceGroup name.
            :param account_name: Azure storage account name.

            :returns: The StorageAccount object, or None.
        """
        client = self._storage()
        rtnval = get_or_none(getter=client.storage_accounts.get_properties,
                             resource_group_name=resource_group,
                             account_name=account_name)
        return rtnval

    def resolve_account(self, *, resource_group: str, run_id: str,
                        name: str) -> Tuple[str, Optional[Any]]:
        """
            Find the storage account of one bucket of the run.

            The run-scoped name is tried first; an account there that does
            not carry this run's (owner, run-id, name) tags is never adopted
            (D42 P2).  Otherwise the legacy name is matched when its tags
            name this run and bucket (D42 P1).

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.
            :param name: Neutral bucket name.

            :returns: ``(account_name, account_or_None)``; the name is the
                      one to create when the account is None.

            :raises: ProvisioningOwnershipError for a foreign account.
        """
        current = storage_account_name(run_id=run_id, name=name)
        existing = self.find(resource_group=resource_group,
                             account_name=current)
        if existing is not None:
            tags = getattr(existing, "tags", None)
            if not matches_run_and_name(azure_tags=tags, run_id=run_id,
                                        resource_name=name):
                flat = tag_dict_from_azure(azure_tags=tags)
                raise_foreign_resource_conflict(
                    kind="storage_account", name=current,
                    marker=flat.get(RUN_ID_TAG_KEY, None), run_id=run_id,
                    venue_name="azure")
            rtnval = (current, existing)
            return rtnval

        legacy = legacy_storage_account_name(run_id=run_id, name=name)
        if legacy != current:
            old = self.find(resource_group=resource_group,
                            account_name=legacy)
            if old is not None and matches_run_and_name(
                    azure_tags=getattr(old, "tags", None), run_id=run_id,
                    resource_name=name):
                rtnval = (legacy, old)
                return rtnval

        rtnval = (current, None)
        return rtnval

    def find_container(self, *, resource_group: str, account_name: str,
                       container_name: str) -> Optional[Any]:
        """
            Find an existing blob container in a storage account.

            :param resource_group: ResourceGroup name.
            :param account_name: Azure storage account name.
            :param container_name: Blob container name.

            :returns: The BlobContainer object, or None.
        """
        client = self._storage()
        rtnval = get_or_none(getter=client.blob_containers.get,
                             resource_group_name=resource_group,
                             account_name=account_name,
                             container_name=container_name)
        return rtnval

    def ensure(self, *, desired: CloudObjectBucket, resource_group: str,
               location: str, run_id: str,
               default_tags: List[Dict[str, str]],
               aspects: Any) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a Blob container.

            :param desired: Desired CloudObjectBucket.
            :param resource_group: ResourceGroup name.
            :param location: Azure location.
            :param run_id: Run identifier (used for owner tagging).
            :param default_tags: Venue default tags.
            :param aspects: Aspects.

            :returns: A ProvisionedResource describing the container.
        """
        client = self._storage()
        account, existing = self.resolve_account(
            resource_group=resource_group, run_id=run_id, name=desired.name)

        if existing is None:
            tags = azure_tags_for(run_id=run_id, resource_name=desired.name,
                                  resource_kind=self.KIND,
                                  extra=dict(desired.tags),
                                  defaults=default_tags)
            params: Dict[str, Any] = {
                "location": location,
                "sku": {"name": "Standard_LRS"},
                "kind": "StorageV2",
                "tags": tags,
            }
            poller = client.storage_accounts.begin_create(
                resource_group_name=resource_group, account_name=account,
                parameters=params,
            )
            existing = resolve_poller(
                poller=poller, aspects=aspects,
                description="create storage account {}".format(account),
            )

        container_name = desired.name.lower().replace("_", "-")
        container = self.find_container(resource_group=resource_group,
                                        account_name=account,
                                        container_name=container_name)
        if container is None:
            # ARM's container PUT is create-or-replace and is answered
            # synchronously, so there is no already-exists answer to
            # tolerate; any failure is real and reaches the caller rather
            # than reporting a bucket that has no container.
            client.blob_containers.create(
                resource_group_name=resource_group, account_name=account,
                container_name=container_name, blob_container={},
            )

        attributes: Dict[str, Any] = {}
        attributes["storage_account"] = account
        attributes["container_name"] = container_name
        attributes["resource_group"] = resource_group
        attributes["versioning"] = desired.versioning

        rtnval = ProvisionedResource(
            kind=self.KIND, name=desired.name,
            venue_id=getattr(existing, "id", account),
            attributes=attributes,
            tags=from_azure(azure_tags=getattr(existing, "tags", None)),
        )
        return rtnval

    def destroy(self, *, resource_group: str,
                run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned storage account in the ResourceGroup.

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.
            :param aspects: Aspects (bound the delete pollers).
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed storage account names.
        """
        client = self._storage()
        deleted: List[str] = []
        local_sweep = sweep if sweep is not None else DestroySweep(
            venue_name="azure")
        try:
            listing = list(client.storage_accounts.list_by_resource_group(
                resource_group_name=resource_group
            ))
        except ResourceNotFoundError:
            # Resource group / listing target absent -> nothing owned.
            rtnval = deleted
            return rtnval
        except Exception as xcpt:
            # Do NOT mask a transient/auth/list failure as 'nothing owned';
            # that under-reports ownership and corrupts inventory/destroy.
            logger.warning("Failed to list Azure %s in resource_group=%s: %s" % (self.KIND, resource_group, xcpt))
            raise

        for account in listing:
            if not belongs_to_run(azure_tags=getattr(account, "tags", None),
                                  run_id=run_id):
                continue
            account_name = getattr(account, "name", "")
            done = local_sweep.attempt(
                step="{} {}".format(self.KIND, account_name),
                func=lambda account_name=account_name: client.storage_accounts.delete(
                    resource_group_name=resource_group,
                    account_name=account_name,
                ))
            if done:
                deleted.append(account_name)

        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval

    def list_owned(self, *, resource_group: str,
                   run_id: str) -> List[ProvisionedResource]:
        """
            Return every owned storage account in the ResourceGroup.

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._storage()
        out: List[ProvisionedResource] = []
        try:
            listing = list(client.storage_accounts.list_by_resource_group(
                resource_group_name=resource_group
            ))
        except ResourceNotFoundError:
            # Resource group / listing target absent -> nothing owned.
            rtnval = out
            return rtnval
        except Exception as xcpt:
            # Do NOT mask a transient/auth/list failure as 'nothing owned';
            # that under-reports ownership and corrupts inventory/destroy.
            logger.warning("Failed to list Azure %s in resource_group=%s: %s" % (self.KIND, resource_group, xcpt))
            raise

        for account in listing:
            live_tags = getattr(account, "tags", None)
            if not belongs_to_run(azure_tags=live_tags, run_id=run_id):
                continue
            flat = live_tags if isinstance(live_tags, dict) else {}
            neutral_name = flat.get("ccai:resource-name", "")
            if len(neutral_name) == 0:
                continue
            attributes: Dict[str, Any] = {}
            attributes["storage_account"] = getattr(account, "name", "")
            attributes["resource_group"] = resource_group
            out.append(ProvisionedResource(
                kind=self.KIND, name=neutral_name,
                venue_id=getattr(account, "id",
                                 getattr(account, "name", "x")),
                attributes=attributes,
                tags=from_azure(azure_tags=live_tags),
            ))

        rtnval = out
        return rtnval
