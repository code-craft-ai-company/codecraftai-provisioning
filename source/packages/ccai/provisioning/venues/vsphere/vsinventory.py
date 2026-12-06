"""
    .. module:: vsinventory
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VsInventory — enumerates VSphere venue resources owned by a
        provisioning run.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import os

from typing import Any, Dict, List

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)


class VsInventory:
    """
        Enumerates the VMs a run created.

        A run's VMs are the VMs carrying its ownership tag (category
        ``codecraftai-run-id``, tag = run id; MYT-427), so the inventory
        works with or without the spec.  Neutral names come from the spec
        when there is one, otherwise from the ``<run-id>-<name>`` VM name.
        A VM named like the run's but not carrying the tag is not listed.
    """

    def __init__(self, *, ops: Any) -> None:
        """
            Construct a VsInventory.

            :param ops: A VSphereOps facade.
        """
        self._ops: Any = ops
        return

    def list_run(self, *, spec: Any, run_id: str, aspects: Any
                 ) -> List[ProvisionedResource]:
        """
            Enumerate run-owned VMs.

            :param spec: The VSphereSpec (used to map prefixed names back to
                         neutral names), or None.
            :param run_id: Run identifier.
            :param aspects: Behaviour controls.

            :returns: A list of ProvisionedResource entries with observed
                      IP addresses (empty when the run tag does not exist).
        """
        out: List[ProvisionedResource] = []

        tag_id = self._ops.find_run_tag(run_id=run_id, aspects=aspects)
        if tag_id is None:
            rtnval = out
            return rtnval
        tagged_vm_ids = self._ops.list_tagged_vm_ids(tag_id=tag_id,
                                                     aspects=aspects)

        vm_name_to_neutral: Dict[str, str] = {}
        if spec is not None:
            for instance in spec.instances:
                vm_name_to_neutral["{}-{}".format(run_id, instance.name)] = \
                    instance.name
        prefix = "{}-".format(run_id)

        for vm in self._ops.list_vms(aspects=aspects):
            vm_name = getattr(vm, "name", None)
            vm_id = getattr(vm, "vm", vm_name)
            if vm_name is None or vm_id not in tagged_vm_ids:
                continue
            neutral_name = vm_name_to_neutral.get(vm_name, None)
            if neutral_name is None:
                neutral_name = vm_name[len(prefix):] \
                    if vm_name.startswith(prefix) else vm_name
            ip_addresses = getattr(vm, "ip_addresses", None)
            attributes: Dict[str, Any] = {
                "vm_name": vm_name,
                "power_state": getattr(vm, "power_state", None),
                "ip_addresses": list(ip_addresses) if ip_addresses is not None else [],
            }
            out.append(ProvisionedResource(
                kind="instance", name=neutral_name,
                venue_id=vm_id,
                attributes=attributes,
            ))

        # Port groups are pre-provisioned, not owned by the run, so they
        # are not part of the run's inventory.

        rtnval = out
        return rtnval

    @staticmethod
    def persist(*, resources: List[ProvisionedResource], run_id: str,
                output_root: str = ".output/provisioning") -> str:
        """
            Persist the inventory to a run-scoped JSON file.

            :param resources: The resources to persist.
            :param run_id: Run identifier (the per-run directory name).
            :param output_root: Root directory for provisioning output.

            :returns: The path of the written inventory file.
        """
        run_dir = os.path.join(output_root, run_id)
        os.makedirs(run_dir, exist_ok=True)
        out_path = os.path.join(run_dir, "vsphere-inventory.json")

        records: List[Dict[str, Any]] = []
        for resource in resources:
            records.append({
                "kind": resource.kind,
                "name": resource.name,
                "venue_id": resource.venue_id,
                "attributes": resource.attributes,
            })

        with open(out_path, "w", encoding="utf-8") as out_file:
            json.dump(records, out_file, indent=2, sort_keys=True)

        rtnval = out_path
        return rtnval
