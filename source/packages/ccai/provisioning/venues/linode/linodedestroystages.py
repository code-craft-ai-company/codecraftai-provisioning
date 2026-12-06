"""
    .. module:: linodedestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LinodeDestroyStages — reverse-order teardown of owned Linode
               resources with VPN control-plane device cleanup.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.vpncleanup import (
    delete_vpn_device, deregister_devices_by_hostname
)

from ccai.provisioning.venues.linode.linodereader import LinodeReader
from ccai.provisioning.venues.linode.linodespec import LinodeSpec
from ccai.provisioning.venues.linode.linodeuserdatarenderer import (
    LinodeUserDataRenderer
)


class LinodeDestroyStages:
    """
        Reverse-order teardown for the Linode venue.

        Destroys DNS records -> buckets -> instances -> VPN devices ->
        volumes -> SSH keys -> firewalls -> VPC subnets -> VPCs.  Instances
        go before volumes: deleting an instance releases its volumes, and an
        attached volume cannot be deleted.  Every step is attempted; the
        failures are collected and raised together at the end (D42 P3,
        MYT-164) so a refused delete is never reported as success.
    """

    def __init__(self, *, client: Any, reader: LinodeReader,
                 vpn_control_plane: Optional[Any] = None) -> None:
        """
            Construct a LinodeDestroyStages.

            :param client: A :class:`LinodeRestClient`-compatible object.
            :param reader: A LinodeReader.
            :param vpn_control_plane: Optional IVPNControlPlane impl.
        """
        self._client: Any = client
        self._reader: LinodeReader = reader
        self._vpn_control_plane: Optional[Any] = vpn_control_plane
        return

    def destroy(self, *, spec: Optional[LinodeSpec], run_id: str,
                vpn_records: List[Dict[str, Any]], aspects: Any) -> None:
        """
            Destroy every owned resource in reverse dependency order.

            :param spec: The LinodeSpec, or None.
            :param run_id: The run identifier.
            :param vpn_records: VPN device records captured at apply time.
            :param aspects: Aspects.

            :raises: ProvisioningDestroyError after the sweep when any
                delete failed.
        """
        sweep = DestroySweep(venue_name="linode")

        # 1. DNS records: only the values the spec declares.
        if spec is not None:
            for record in spec.dns_records:
                live_records = sweep.run(
                    step="list dns {}".format(record.name),
                    func=lambda record=record: self._reader.find_dns_records(
                        zone=record.zone, name=record.name,
                        record_type=record.record_type))
                for live in live_records or []:
                    if getattr(live, "target", None) not in record.values:
                        continue
                    sweep.run(step="dns {}".format(record.name),
                              func=live.delete)

        # 2. Object Storage buckets.
        if spec is not None:
            for bucket in spec.buckets:
                existing = sweep.run(
                    step="find bucket {}".format(bucket.name),
                    func=lambda bucket=bucket: self._reader.find_bucket(
                        name=bucket.name))
                if existing is not None:
                    sweep.run(step="bucket {}".format(bucket.name),
                              func=existing.delete)

        # 3. Instances.
        instances = sweep.run(
            step="list instances", func=lambda: self._reader.all_owned(
                collection=list(self._client.linode.instances())))
        for instance in instances or []:
            sweep.run(step="instance {}".format(getattr(instance, "label", "")),
                      func=instance.delete)

        # 4. VPN control-plane devices: by the join hostnames recomputed
        #    from the spec (MYT-595) plus any device id recorded post-apply.
        if self._vpn_control_plane is not None:
            if spec is not None:
                hostnames = [
                    LinodeUserDataRenderer.render_join_hostname(
                        instance=inst, index=index, run_id=run_id)
                    for index, inst in enumerate(spec.instances)
                    if inst.vpn_join is not None]
                deregister_devices_by_hostname(
                    vpn_control_plane=self._vpn_control_plane,
                    hostnames=hostnames, aspects=aspects)
            for record in vpn_records:
                device_id = record.get("vpn_device_id", None)
                if device_id is None or len(str(device_id)) == 0:
                    continue
                delete_vpn_device(
                    vpn_control_plane=self._vpn_control_plane,
                    device_id=device_id, aspects=aspects)

        # 5. Block Storage volumes: detach only those still attached.
        volumes = sweep.run(
            step="list volumes", func=lambda: self._reader.all_owned(
                collection=list(self._client.volumes())))
        for volume in volumes or []:
            sweep.run(step="volume {}".format(getattr(volume, "label", "")),
                      func=lambda volume=volume: self._delete_volume(
                          volume=volume))

        # 6. SSH keys.
        if spec is not None:
            for kp in spec.keypairs:
                existing = sweep.run(
                    step="find ssh key {}".format(kp.name),
                    func=lambda kp=kp: self._reader.find_sshkey(name=kp.name))
                if existing is not None:
                    sweep.run(step="ssh key {}".format(kp.name),
                              func=existing.delete)

        # 7. Cloud Firewalls.
        firewalls = sweep.run(
            step="list firewalls", func=lambda: self._reader.all_owned(
                collection=list(self._client.networking.firewalls())))
        for firewall in firewalls or []:
            sweep.run(step="firewall {}".format(getattr(firewall, "label", "")),
                      func=firewall.delete)

        # 8. VPC subnets + VPCs (description marker or exact label).
        network_names = ([net.name for net in spec.networks]
                         if spec is not None else None)
        vpcs = sweep.run(step="list vpcs",
                         func=lambda: self._reader.owned_vpcs(
                             names=network_names))
        for vpc in vpcs or []:
            vpc_label = getattr(vpc, "label", "")
            for subnet in list(getattr(vpc, "subnets", None) or []):
                sweep.run(step="subnet {} of {}".format(
                              getattr(subnet, "label", ""), vpc_label),
                          func=subnet.delete)
            sweep.run(step="vpc {}".format(vpc_label), func=vpc.delete)

        sweep.raise_if_failed()
        return

    @staticmethod
    def _delete_volume(*, volume: Any) -> None:
        """
            Detach a volume when it is still attached, then delete it.

            :param volume: A Linode volume SDK object.
        """
        if getattr(volume, "linode_id", None) is not None:
            volume.detach()
        volume.delete()
        return
