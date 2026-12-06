"""
    .. module:: nicmanager
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Azure Network Interface (NIC) manager for the Azure venue.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.venues.azure.azureidempotency import (
    belongs_to_run, get_or_none
)
from ccai.provisioning.venues.azure.azuresessionfactory import (
    AzureSessionFactory
)
from ccai.provisioning.venues.azure.azuretagging import (
    azure_tags_for, from_azure
)
from ccai.provisioning.venues.azure.azuretask import resolve_poller



from ccai.restclient.azure.azurearmerror import ResourceNotFoundError
from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger

logger = getEnhancedLogger()

class NicManager:
    """
        Manager for Azure Network Interfaces.

        Azure VMs require an explicit NIC; one NIC is created per VM and
        bound to the VM's subnet (and optional public IP).  NICs are tagged
        with the venue owner/run/name tag triple.
    """

    KIND: str = "nic"

    def __init__(self, *, session_factory: AzureSessionFactory) -> None:
        """
            Construct a NicManager.

            :param session_factory: AzureSessionFactory.
        """
        self._session_factory: AzureSessionFactory = session_factory
        return

    def _network(self) -> Any:
        """
            Return the NetworkManagementClient.

            :returns: A NetworkManagementClient.
        """
        rtnval = self._session_factory.network_client()
        return rtnval

    def _nic_name(self, *, instance_name: str) -> str:
        """
            Build the NIC name derived from the owning instance.

            :param instance_name: Neutral instance name.

            :returns: The NIC name.
        """
        rtnval = "{}-nic".format(instance_name)
        return rtnval

    def find(self, *, resource_group: str,
             instance_name: str) -> Optional[Any]:
        """
            Find an existing NIC for an instance.

            :param resource_group: ResourceGroup name.
            :param instance_name: Neutral instance name.

            :returns: The NetworkInterface object, or None.
        """
        client = self._network()
        rtnval = get_or_none(
            getter=client.network_interfaces.get,
            resource_group_name=resource_group,
            network_interface_name=self._nic_name(
                instance_name=instance_name
            ),
        )
        return rtnval

    def ensure(self, *, instance_name: str, resource_group: str,
               location: str, subnet_id: str, public_ip_id: Optional[str],
               run_id: str, default_tags: List[Dict[str, str]],
               aspects: Any,
               nsg_id: Optional[str] = None) -> ProvisionedResource:
        """
            Match-then-act create-or-reuse for a VM NIC.

            :param instance_name: Neutral instance name.
            :param resource_group: ResourceGroup name.
            :param location: Azure location.
            :param subnet_id: Azure subnet id the NIC binds to.
            :param public_ip_id: Optional public-IP resource id, or None.
            :param run_id: Run identifier (used for owner tagging).
            :param default_tags: Venue default tags.
            :param aspects: Aspects.
            :param nsg_id: The instance's NSG id, associated with this NIC
                           only (MYT-225), or None.

            :returns: A ProvisionedResource describing the NIC.
        """
        client = self._network()
        nic_name = self._nic_name(instance_name=instance_name)
        existing = self.find(resource_group=resource_group,
                             instance_name=instance_name)

        if existing is None:
            ip_config: Dict[str, Any] = {
                "name": "{}-ipcfg".format(instance_name),
                "subnet": {"id": subnet_id},
                "private_ip_allocation_method": "Dynamic",
            }
            if public_ip_id is not None and len(public_ip_id) > 0:
                # MYT-159: the public IP goes with the VM.
                ip_config["public_ip_address"] = {"id": public_ip_id,
                                                  "delete_option": "Delete"}

            tags = azure_tags_for(run_id=run_id, resource_name=nic_name,
                                  resource_kind=self.KIND,
                                  defaults=default_tags)
            params: Dict[str, Any] = {
                "location": location,
                "ip_configurations": [ip_config],
                "tags": tags,
            }
            if nsg_id is not None and len(nsg_id) > 0:
                params["network_security_group"] = {"id": nsg_id}
            poller = client.network_interfaces.begin_create_or_update(
                resource_group_name=resource_group,
                network_interface_name=nic_name,
                parameters=params,
            )
            existing = resolve_poller(poller=poller, aspects=aspects,
                                      description="create nic {}".format(
                                          nic_name
                                      ))

        attributes: Dict[str, Any] = {}
        attributes["nic_name"] = nic_name
        attributes["resource_group"] = resource_group
        attributes["subnet_id"] = subnet_id
        if nsg_id is not None and len(nsg_id) > 0:
            attributes["nsg_id"] = nsg_id

        rtnval = ProvisionedResource(
            kind=self.KIND, name=nic_name,
            venue_id=getattr(existing, "id", nic_name),
            attributes=attributes,
            tags=from_azure(azure_tags=getattr(existing, "tags", None)),
        )
        return rtnval

    def list_owned(self, *, resource_group: str,
                   run_id: str) -> List[ProvisionedResource]:
        """
            Return every owned NIC in the ResourceGroup for the run.

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.

            :returns: List of ProvisionedResource entries.
        """
        client = self._network()
        out: List[ProvisionedResource] = []
        try:
            listing = list(client.network_interfaces.list(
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

        for nic in listing:
            live_tags = getattr(nic, "tags", None)
            if not belongs_to_run(azure_tags=live_tags, run_id=run_id):
                continue
            nic_name = getattr(nic, "name", "")
            attributes: Dict[str, Any] = {}
            attributes["nic_name"] = nic_name
            attributes["resource_group"] = resource_group
            out.append(ProvisionedResource(
                kind=self.KIND, name=nic_name,
                venue_id=getattr(nic, "id", nic_name),
                attributes=attributes,
                tags=from_azure(azure_tags=live_tags),
            ))

        rtnval = out
        return rtnval

    def destroy(self, *, resource_group: str,
                run_id: str, aspects: Any,
                sweep: Optional[DestroySweep] = None) -> List[str]:
        """
            Destroy every owned NIC in the ResourceGroup for the run.

            :param resource_group: ResourceGroup name.
            :param run_id: Run identifier.
            :param aspects: Aspects (bound the delete pollers).
            :param sweep: The destroy sweep collecting failures (D42 P3);
                          when None, failures are raised at the end.

            :returns: List of destroyed NIC names.
        """
        client = self._network()
        deleted: List[str] = []
        local_sweep = sweep if sweep is not None else DestroySweep(
            venue_name="azure")
        try:
            listing = list(client.network_interfaces.list(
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

        for nic in listing:
            if not belongs_to_run(azure_tags=getattr(nic, "tags", None),
                                  run_id=run_id):
                continue
            nic_name = getattr(nic, "name", "")
            done = local_sweep.attempt(
                step="{} {}".format(self.KIND, nic_name),
                func=lambda nic_name=nic_name: resolve_poller(
                    poller=client.network_interfaces.begin_delete(
                        resource_group_name=resource_group,
                        network_interface_name=nic_name,
                    ),
                    aspects=aspects,
                    description="delete {} {}".format(self.KIND, nic_name)))
            if done:
                deleted.append(nic_name)

        if sweep is None:
            local_sweep.raise_if_failed()
        rtnval = deleted
        return rtnval
