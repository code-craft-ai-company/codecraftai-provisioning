"""
    .. module:: nebiusdestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: NebiusDestroyStages — reverse-order teardown for a NebiusSpec.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.nebius.nebiusownership import (
    client_aspects, run_key_name, wait_for_task
)
from ccai.provisioning.venues.vpncleanup import delete_vpn_device


class NebiusDestroyStages:
    """
        Reverse-order teardown for a NebiusSpec.

        Destroy reverses the apply order: Instances → Disks → GPU Cluster →
        SSH keys → Security Groups → Subnets → VPCs.  Only resources carrying
        this run's label (or, for the client-held SSH keys, this run's key
        names) are touched, and a repeated destroy finds nothing left.
        Shared filesystems are attach-only: they leave with the terminated
        instances and are themselves left intact.  The security groups'
        rules are all removed before any group is deleted, so a rule naming
        another of the run's groups never blocks that group's deletion.
        After instances are terminated the VPN control plane (when supplied)
        de-registers each joined device.
    """

    def __init__(self, *, client: Any, vpn_control_plane: Any = None
                 ) -> None:
        """
            Construct a NebiusDestroyStages.

            :param client: The NebiusClient (or mock).
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
        """
        self._client: Any = client
        self._vpn_control_plane: Any = vpn_control_plane
        return

    @staticmethod
    def _is_owned(*, record: Any, run_id: str) -> bool:
        """
            Return whether a Nebius record carries the run-id ownership
            label.

            :param record: A typed Nebius record.
            :param run_id: The provisioning run identifier.

            :returns: ``True`` when the record is owned by the run.
        """
        labels = getattr(record, "labels", None)
        if labels is None:
            rtnval = False
            return rtnval
        rtnval = (labels.get("codecraftai-run-id", None) == run_id)
        return rtnval

    def destroy(self, *, spec: Any, run_id: str,
                vpn_records: List[Dict[str, Any]], aspects: Any) -> None:
        """
            Tear down every owned resource in reverse dependency order.

            :param spec: The NebiusSpec.
            :param run_id: The provisioning run identifier.
            :param vpn_records: VPN device records captured during apply.
            :param aspects: Aspects.

            :returns: ``None``.

            :raises: ProvisioningDestroyError after the sweep when any
                delete failed (D42 P3).
        """
        parent_id = spec.parent_id
        sweep = DestroySweep(venue_name="nebius")
        rest = client_aspects(aspects=aspects)

        # 1. Instances — terminate every owned VM and wait for each
        #    termination: the VM's disks and NIC hold the disks and subnets
        #    deleted below.
        existing_vms = self._client.vms.list(project_id=parent_id,
                                             aspects=rest)
        for vm in existing_vms:
            if self._is_owned(record=vm, run_id=run_id):
                sweep.run(step="terminate VM {}".format(vm.id),
                          func=lambda vm_id=vm.id: wait_for_task(
                              handle=self._client.vms.terminate(
                                  vm_id=vm_id, aspects=rest),
                              action="terminate VM {}".format(vm_id),
                              aspects=rest))

        # 2. VPN control-plane device cleanup.
        if self._vpn_control_plane is not None:
            for record in vpn_records:
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                sweep.run(step="deregister VPN device {}".format(device_id),
                          func=lambda device_id=device_id: delete_vpn_device(
                              vpn_control_plane=self._vpn_control_plane,
                              device_id=device_id, aspects=aspects))

        # 3. Disks.
        existing_disks = self._client.disks.list(project_id=parent_id,
                                                 aspects=rest)
        for disk in existing_disks:
            if self._is_owned(record=disk, run_id=run_id):
                sweep.run(step="delete disk {}".format(disk.id),
                          func=lambda disk_id=disk.id: self._client.disks.delete(
                              disk_id=disk_id, aspects=rest))

        # 4. GPU Clusters (placement groups).
        existing_pgs = self._client.placement_groups.list(
            project_id=parent_id, aspects=rest,
        )
        for pg in existing_pgs:
            if self._is_owned(record=pg, run_id=run_id):
                sweep.run(
                    step="delete placement group {}".format(pg.id),
                    func=lambda pg_id=pg.id:
                        self._client.placement_groups.delete(
                            placement_group_id=pg_id, aspects=rest))

        # 5. SSH keys — only the keys registered under this run's names.
        #    Nebius has no SSH-key resource: the keys live in the client's
        #    registry (and in the terminated VMs' cloud-init), so this only
        #    forgets them.  A key named after the bare key pair (earlier
        #    releases) may be an operator's and is left alone.
        wanted_keys = set(run_key_name(keypair_name=kp.name, run_id=run_id)
                          for kp in spec.keypairs)
        existing_keys = self._client.ssh_keys.list(aspects=rest)
        for key in existing_keys:
            if key.name in wanted_keys:
                sweep.run(step="delete SSH key {}".format(key.name),
                          func=lambda key_id=key.id: self._client.ssh_keys.delete(
                              key_id=key_id, aspects=rest))

        # 6. Security groups + 7. Subnets — scoped per owned VPC.
        existing_vpcs = self._client.vpcs.list(project_id=parent_id,
                                               aspects=rest)
        owned_vpcs = [vpc for vpc in existing_vpcs
                      if self._is_owned(record=vpc, run_id=run_id)]

        owned_sgs: Dict[str, List[Any]] = {}
        for vpc in owned_vpcs:
            owned_sgs[vpc.id] = [
                sg for sg in self._client.security_groups.list(
                    vpc_id=vpc.id, aspects=rest)
                if self._is_owned(record=sg, run_id=run_id)]
            for sg in owned_sgs[vpc.id]:
                sweep.run(
                    step="remove rules of security group {}".format(sg.id),
                    func=lambda sg_id=sg.id:
                        self._client.security_groups.set_rules(
                            sg_id=sg_id, ingress=[], egress=[],
                            aspects=rest))

        for vpc in owned_vpcs:
            for sg in owned_sgs[vpc.id]:
                sweep.run(
                    step="delete security group {}".format(sg.id),
                    func=lambda sg_id=sg.id:
                        self._client.security_groups.delete(
                            sg_id=sg_id, aspects=rest))

            existing_subnets = self._client.subnets.list(vpc_id=vpc.id,
                                                         aspects=rest)
            for subnet in existing_subnets:
                if self._is_owned(record=subnet, run_id=run_id):
                    sweep.run(
                        step="delete subnet {}".format(subnet.id),
                        func=lambda subnet_id=subnet.id:
                            self._client.subnets.delete(
                                subnet_id=subnet_id, aspects=rest))

        # 8. VPCs.
        for vpc in owned_vpcs:
            sweep.run(step="delete VPC {}".format(vpc.id),
                      func=lambda vpc_id=vpc.id: self._client.vpcs.delete(
                          vpc_id=vpc_id, aspects=rest))

        sweep.raise_if_failed()
        return
