"""
    .. module:: vultrdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VultrDestroyStages — reverse-order owned-resource teardown.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import time

from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vultr.vultrclient import VultrClient
from ccai.provisioning.venues.vultr.vultrresources import (
    VPC_ENDPOINTS, list_owned_raw
)


# Defaults for the wait until deleted instances are gone, used when the
# caller passes no aspects.
_DEFAULT_WAIT_TIMEOUT: float = 600.0
_DEFAULT_WAIT_INTERVAL: float = 10.0


class VultrDestroyStages:
    """
        Reverse-order teardown of every owned Vultr resource for a run.

        Destroy walks DNS → Object Storage → Instances (then waits until
        they are gone, which detaches their block storage) → Block Storage
        → SSH Keys → Firewall Groups → VPCs.  Every step is attempted; the
        failures are raised together at the end (D42 P3).  Instance VPN
        device cleanup is delegated to the provisioner.
    """

    def __init__(self, *, client: VultrClient) -> None:
        """
            Construct a VultrDestroyStages.

            :param client: A VultrClient.
        """
        self._client: VultrClient = client
        return

    def destroy(self, *, spec: Any, run_id: str, aspects: Any = None,
                sweep: Optional[DestroySweep] = None
                ) -> List[Dict[str, Any]]:
        """
            Destroy every owned resource in reverse apply order.

            :param spec: The VultrSpec (may be None).
            :param run_id: The provisioning run identifier.
            :param aspects: Aspects supplying ``verify_timeout`` /
                ``verify_interval`` for the instance-deletion wait.
            :param sweep: Optional caller-owned :class:`DestroySweep`; when
                given the caller raises the failures (after its own steps),
                otherwise destroy raises them itself.

            :returns: A list of VPN device records harvested from deleted
                      instances so the caller can de-register them.

            :raises: :class:`ProvisioningDestroyError` when a step failed
                and no ``sweep`` was passed.
        """
        own_sweep = sweep is None
        if sweep is None:
            sweep = DestroySweep(venue_name="vultr")

        # 1. DNS records — remove the values the spec declared.
        if spec is not None:
            for record in spec.dns_records:
                sweep.run(step="dns {} {} in {}".format(
                              record.record_type, record.name, record.zone),
                          func=lambda r=record: self._destroy_dns_record(
                              record=r, sweep=sweep))

        # 2. Object Storage subscriptions.
        self._destroy_collection(path="/object-storage",
                                 collection_key="object_storages",
                                 run_id=run_id, sweep=sweep)

        # 3. Instances — capture VPN device records, delete, then wait
        #    until they are gone so their block storage is detached.
        vpn_records: List[Dict[str, Any]] = []
        instances = sweep.run(
            step="list instances",
            func=lambda: list_owned_raw(client=self._client,
                                        path="/instances",
                                        collection_key="instances",
                                        run_id=run_id)) or []
        deleted_ids: List[str] = []
        for instance in instances:
            instance_id = instance.get("id", "")
            vpn_records.append({
                "instance_id": instance_id,
                "instance_name": instance.get("label", ""),
                "vpn_device_id": None,
            })
            if sweep.attempt(step="delete instance {}".format(instance_id),
                             func=lambda i=instance_id: self._client.delete(
                                 path="/instances/{}".format(i))):
                deleted_ids.append(instance_id)
        if len(deleted_ids) > 0:
            sweep.run(step="wait for instances to be deleted",
                      func=lambda: self._wait_instances_gone(
                          instance_ids=deleted_ids, aspects=aspects))

        # 4. Block Storage — detach any still attached, then delete.
        blocks = sweep.run(
            step="list blocks",
            func=lambda: list_owned_raw(client=self._client, path="/blocks",
                                        collection_key="blocks",
                                        run_id=run_id)) or []
        for block in blocks:
            block_id = block.get("id", "")
            attached = block.get("attached_to_instance", "")
            if attached is not None and len(str(attached)) > 0:
                if not sweep.attempt(
                        step="detach block {}".format(block_id),
                        func=lambda b=block_id: self._client.post(
                            path="/blocks/{}/detach".format(b),
                            json_body={})):
                    continue
            sweep.run(step="delete block {}".format(block_id),
                      func=lambda b=block_id: self._client.delete(
                          path="/blocks/{}".format(b)))

        # 5. SSH keys.
        self._destroy_collection(path="/ssh-keys",
                                 collection_key="ssh_keys", run_id=run_id,
                                 sweep=sweep)

        # 6. Firewall Groups.
        self._destroy_collection(path="/firewalls",
                                 collection_key="firewall_groups",
                                 run_id=run_id, sweep=sweep)

        # 7. VPCs — on /vpcs and on the legacy /vpc2 (D42 P1).
        for vpc_path in VPC_ENDPOINTS:
            self._destroy_collection(path=vpc_path, collection_key="vpcs",
                                     run_id=run_id, sweep=sweep)

        if own_sweep is True:
            sweep.raise_if_failed()
        rtnval = vpn_records
        return rtnval

    def _wait_instances_gone(self, *, instance_ids: List[str],
                             aspects: Any) -> None:
        """
            Poll until none of the deleted instances is listed.

            :param instance_ids: The deleted instance ids.
            :param aspects: Aspects supplying the timeout / interval.

            :returns: ``None``.

            :raises: :class:`TimeoutError` when an instance is still listed
                after the timeout.
        """
        timeout = getattr(aspects, "verify_timeout", _DEFAULT_WAIT_TIMEOUT)
        interval = getattr(aspects, "verify_interval",
                           _DEFAULT_WAIT_INTERVAL)
        deadline = time.monotonic() + float(timeout)
        while True:
            listed = set()
            for entry in self._client.list_all(path="/instances",
                                               collection_key="instances"):
                listed.add(entry.get("id", ""))
            remaining = [i for i in instance_ids if i in listed]
            if len(remaining) == 0:
                return
            if time.monotonic() >= deadline:
                err_msg = ("Vultr instances still listed {}s after their "
                           "delete: {}").format(timeout, ", ".join(remaining))
                raise TimeoutError(err_msg)
            time.sleep(float(interval))

    def _destroy_collection(self, *, path: str, collection_key: str,
                            run_id: str, sweep: DestroySweep) -> None:
        """
            Delete every owned entry at a Vultr list endpoint.

            :param path: The list endpoint path.
            :param collection_key: The list collection key.
            :param run_id: The provisioning run identifier.
            :param sweep: The :class:`DestroySweep` recording failures.
        """
        entries = sweep.run(
            step="list {}".format(path),
            func=lambda: list_owned_raw(client=self._client, path=path,
                                        collection_key=collection_key,
                                        run_id=run_id)) or []
        for entry in entries:
            entry_id = entry.get("id", "")
            sweep.run(step="delete {}/{}".format(path, entry_id),
                      func=lambda e=entry_id: self._client.delete(
                          path="{}/{}".format(path, e)))
        return

    def _destroy_dns_record(self, *, record: Any,
                            sweep: Optional[DestroySweep] = None) -> None:
        """
            Delete the DNS entries a declared CloudDnsRecord created: the
            same name and type AND a value the record declares (mirroring
            apply's read-before-create).  Other values at the same name —
            an SPF TXT, another team's record — are kept.

            :param record: The CloudDnsRecord.
            :param sweep: Optional :class:`DestroySweep`; without one a
                failure propagates.
        """
        entries = self._client.list_all(
            path="/domains/{}/records".format(record.zone),
            collection_key="records",
        )
        values = list(getattr(record, "values", None) or [])
        for entry in entries:
            if entry.get("name", "") != record.name:
                continue
            if entry.get("type", "") != record.record_type:
                continue
            if entry.get("data", None) not in values:
                continue
            entry_id = entry.get("id", "")
            path = "/domains/{}/records/{}".format(record.zone, entry_id)
            if sweep is None:
                self._client.delete(path=path)
            else:
                sweep.run(step="delete dns record {}".format(entry_id),
                          func=lambda p=path: self._client.delete(path=p))
        return
