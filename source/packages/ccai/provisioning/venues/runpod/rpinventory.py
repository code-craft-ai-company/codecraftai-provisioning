"""
    .. module:: rpinventory
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpInventory — enumerates the RunPod pods and volumes belonging
        to a run and emits ProvisionedResource records.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)

from ccai.provisioning.venues.runpod.rpapplystages import (
    pod_status_attributes
)
from ccai.provisioning.venues.runpod.rpownership import (
    index_run_pods, index_run_volumes
)
from ccai.provisioning.venues.runpod.rpsidecartag import RpSidecarTag


class RpInventory:
    """
        Enumerates the RunPod resources that belong to a run.

        :meth:`list_run` discovers Pods and Network Volumes by their exact
        run-scoped names (:mod:`rpownership`) and emits
        :class:`ProvisionedResource` records. A Pod record carries the public IP when one is allocated and
        the overlay (VPN) IP when it is recorded. Sidecar tags are recovered
        and attached to each Pod record.
    """

    def list_run(self, *, spec: Any, client: Any,
                 overlay_ips: Dict[str, str] = None) -> List[ProvisionedResource]:
        """
            Enumerate the run's Pods and Network Volumes.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.
            :param overlay_ips: Optional ``pod-id -> overlay-IP`` map.

            :returns: A list of :class:`ProvisionedResource` records.
        """
        effective_overlay: Dict[str, str] = {}
        if overlay_ips is not None:
            effective_overlay = overlay_ips

        sidecar = RpSidecarTag(runid=spec.run_id)

        rtnval: List[ProvisionedResource] = []

        owned_pods = index_run_pods(spec=spec, pods=client.list_pods())
        for pod in owned_pods.values():
            attributes: Dict[str, Any] = pod_status_attributes(pod=pod)
            public_ip = getattr(pod, "public_ip", None)
            if public_ip is not None:
                attributes["public_ip"] = public_ip

            overlay_ip = effective_overlay.get(pod.pod_id)
            if overlay_ip is not None:
                attributes["overlay_ip"] = overlay_ip

            tags = sidecar.read(pod_id=pod.pod_id)

            rtnval.append(ProvisionedResource(kind="Pod", name=pod.name,
                                              venue_id=pod.pod_id,
                                              attributes=attributes,
                                              tags=tags))

        owned_volumes = index_run_volumes(
            spec=spec, volumes=client.list_network_volumes())
        for volume in owned_volumes.values():

            volume_attributes: Dict[str, Any] = {
                "size_gb": getattr(volume, "size_gb", 0),
                "data_center_id": getattr(volume, "data_center_id", ""),
            }
            rtnval.append(ProvisionedResource(kind="NetworkVolume",
                                              name=volume.name,
                                              venue_id=volume.volume_id,
                                              attributes=volume_attributes))

        return rtnval


__all__ = ["RpInventory"]
