"""
    .. module:: rpapplystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: RpApplyStages — the ensure-volumes and apply-pods stages of
        the RunPod workload provisioner apply lifecycle.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import shlex

from typing import Any, Dict, List, Optional

from ccai.restclient.runpod.enums.runpodcloudtype import RunpodCloudType
from ccai.restclient.runpod.specs.runpodnetworkvolumespec import (
    RunpodNetworkVolumeSpec
)
from ccai.restclient.runpod.specs.runpodpodlaunchspec import (
    RunpodPodLaunchSpec
)

from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)

from ccai.provisioning.venues.runpod.rpcontainerstartrenderer import (
    RpContainerStartRenderer, TS_AUTHKEY_ENV
)
from ccai.provisioning.venues.runpod.rpnaming import (
    run_pod_name, run_volume_name
)
from ccai.provisioning.venues.runpod.rpresolver import RpResolver
from ccai.provisioning.venues.runpod.runpodworkloadspec import (
    RUNPOD_TIER_COMMUNITY, require_supported_tier
)


def pod_status_attributes(*, pod: Any) -> Dict[str, Any]:
    """
        Build the status attributes of a pod record.

        REST v2 reports the pod's actual ``status``; ``desired_status`` is a
        deprecated alias of it in restclient-runpod 2.x and is kept in the
        attributes under its old key for existing readers.

        :param pod: The RunPod pod record.

        :returns: A ``{"status", "desired_status"}`` attribute dictionary.
    """
    status = getattr(pod, "status", None)
    if status is None:
        status = getattr(pod, "desired_status", "")

    rtnval: Dict[str, Any] = {"status": status, "desired_status": status}
    return rtnval


class RpApplyStages:
    """
        The apply-lifecycle stages of the RunPod workload provisioner.

        :meth:`ensure_network_volumes` realises the declared Network Volumes
        idempotently. :meth:`apply_pods` translates each :class:`WorkloadJob`
        / :class:`WorkloadService` into a RunPod pod, honouring the requested
        Secure vs Community tier and rendering the userspace-Tailscale-aware
        container start script. Both stages are idempotent — the interop
        client's idempotent create / re-discovery semantics mean an apply on
        already-realised resources mutates nothing.
    """

    def __init__(self, *, resolver: Optional[RpResolver] = None,
                 renderer: Optional[RpContainerStartRenderer] = None) -> None:
        """
            Construct an :class:`RpApplyStages`.

            :param resolver: Optional :class:`RpResolver`.
            :param renderer: Optional :class:`RpContainerStartRenderer`.

            :returns: ``None``.
        """
        self._resolver = resolver if resolver is not None else RpResolver()
        self._renderer = renderer
        if self._renderer is None:
            self._renderer = RpContainerStartRenderer()
        return

    def ensure_network_volumes(self, *, spec: Any,
                               client: Any) -> Dict[str, str]:
        """
            Ensure every declared Network Volume exists.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.

            :returns: A dictionary mapping the neutral volume name to the
                realised RunPod volume id.
        """
        rtnval: Dict[str, str] = {}
        for volume_request in spec.network_volumes:
            base = volume_request.get("name", "volume")

            existing_id = volume_request.get("existing_id")
            if existing_id is not None:
                rtnval[base] = existing_id
                continue

            size_gb = volume_request.get("size_gb", 50)
            name = run_volume_name(volume_name_base=base, run_id=spec.run_id)
            volume_spec = RunpodNetworkVolumeSpec(
                name=name, size_gb=size_gb,
                data_center_id=spec.data_center_id)
            volume = client.create_network_volume(spec=volume_spec)
            rtnval[base] = volume.volume_id

        return rtnval

    def apply_pods(self, *, spec: Any, client: Any,
                   volume_ids: Dict[str, str],
                   existing_pods: Dict[str, Any],
                   authkeys: Optional[Dict[str, str]] = None) -> List[ProvisionedResource]:
        """
            Launch a RunPod pod for every workload that is not already
            realised.

            :param spec: The :class:`RunpodWorkloadSpec`.
            :param client: The RunPod interop client.
            :param volume_ids: The neutral-name -> volume-id mapping returned
                by :meth:`ensure_network_volumes`.
            :param existing_pods: The run's live pods keyed by run-scoped pod
                name, used so an already-realised pod is skipped.
            :param authkeys: Optional ``workload-name -> Tailscale auth key``
                map for VPN-joined workloads.

            :returns: The list of :class:`ProvisionedResource` records the
                stage realised or re-confirmed.
        """
        effective_authkeys: Dict[str, str] = {}
        if authkeys is not None:
            effective_authkeys = authkeys

        cloud_type = self._cloud_type(spec=spec)

        rtnval: List[ProvisionedResource] = []
        all_workloads = list(spec.jobs) + list(spec.services)
        for workload in all_workloads:
            name = run_pod_name(workload_name=workload.name,
                                run_id=spec.run_id)

            existing = existing_pods.get(name)
            if existing is not None:
                rtnval.append(self._resource_from_pod(pod=existing))
                continue

            vpn_join = spec.vpn_joins.get(workload.name)
            authkey = effective_authkeys.get(workload.name)
            start_script = self._renderer.render(workload=workload,
                                                 vpn_join=vpn_join,
                                                 authkey=authkey,
                                                 hostname=name)

            launch_spec = self._build_launch_spec(
                workload=workload, name=name, cloud_type=cloud_type,
                start_script=start_script, volume_ids=volume_ids,
                data_center_id=spec.data_center_id, authkey=authkey)
            pod = client.launch_pod(spec=launch_spec)
            rtnval.append(self._resource_from_pod(pod=pod))

        return rtnval

    def _build_launch_spec(self, *, workload: Any, name: str,
                           cloud_type: RunpodCloudType,
                           start_script: str,
                           volume_ids: Dict[str, str],
                           data_center_id: Optional[str] = None,
                           authkey: Optional[str] = None) -> RunpodPodLaunchSpec:
        """
            Build the :class:`RunpodPodLaunchSpec` for a workload.

            Each network volume is mounted at its mount's ``mount_path`` and
            the pod is placed in the spec's data center (REST v2 requires a
            path per volume and volumes in the pod's data center). The start
            script is handed over as ``sh -c '<script>'``, which runs the
            same whether RunPod splits the v2 ``args`` string into argv for
            the image entrypoint or hands it to a shell. A Tailscale auth key
            travels in the pod environment (:data:`TS_AUTHKEY_ENV`), which
            the start script reads and unsets; it is never part of the
            start command.

            :param workload: The workload backing the pod.
            :param name: The composed pod name.
            :param cloud_type: The RunPod capacity-tier cloud type.
            :param start_script: The rendered container start script.
            :param volume_ids: The neutral-name -> volume-id mapping.
            :param data_center_id: The RunPod data center the pod (and its
                network volumes) live in.
            :param authkey: The workload's Tailscale auth key, or ``None``.

            :returns: A populated :class:`RunpodPodLaunchSpec`.
        """
        gpu_type_id = self._resolver.gpu_type_for_workload(workload=workload)
        if gpu_type_id is None:
            gpu_type_id = ""

        gpu_count = 1
        accelerators = getattr(workload, "accelerators", None)
        if accelerators is not None and len(accelerators) > 0:
            gpu_count = getattr(accelerators[0], "count", 1)

        mount_ids: List[str] = []
        mount_paths: Dict[str, str] = {}
        mounts = getattr(workload, "shared_fs_mounts", None)
        if mounts is not None:
            for mount in mounts:
                fs_name = getattr(mount, "filesystem_name", None)
                volume_id = volume_ids.get(fs_name)
                if volume_id is not None:
                    mount_ids.append(volume_id)
                    mount_path = getattr(mount, "mount_path", None)
                    if mount_path is not None:
                        mount_paths[volume_id] = mount_path

        env = dict(getattr(workload, "env", {}) or {})
        if authkey is not None:
            env[TS_AUTHKEY_ENV] = authkey

        data_center_ids = None
        if data_center_id is not None:
            data_center_ids = [data_center_id]

        start_command = "sh -c {}".format(shlex.quote(start_script))

        rtnval = RunpodPodLaunchSpec(
            name=name, gpu_type_id=gpu_type_id, gpu_count=gpu_count,
            image_name=workload.image, volume_mounts=mount_ids,
            volume_mount_paths=mount_paths, data_center_ids=data_center_ids,
            env=env, cloud_type=cloud_type,
            container_start_command=start_command)
        return rtnval

    def _cloud_type(self, *, spec: Any) -> RunpodCloudType:
        """
            Map the spec tier onto a :class:`RunpodCloudType`.

            :param spec: The :class:`RunpodWorkloadSpec`.

            :returns: The matching :class:`RunpodCloudType`.

            :raises: :class:`RpValidationError` when the tier is not a
                supported tier, rather than launching it as Secure Cloud.
        """
        require_supported_tier(tier=spec.tier)

        if spec.tier == RUNPOD_TIER_COMMUNITY:
            rtnval = RunpodCloudType.COMMUNITY
            return rtnval

        rtnval = RunpodCloudType.SECURE
        return rtnval

    def _resource_from_pod(self, *, pod: Any) -> ProvisionedResource:
        """
            Adapt a RunPod pod record into a :class:`ProvisionedResource`.

            :param pod: The RunPod pod record.

            :returns: A populated :class:`ProvisionedResource`.
        """
        attributes: Dict[str, Any] = pod_status_attributes(pod=pod)
        public_ip = getattr(pod, "public_ip", None)
        if public_ip is not None:
            attributes["public_ip"] = public_ip

        rtnval = ProvisionedResource(kind="Pod", name=pod.name,
                                     venue_id=pod.pod_id,
                                     attributes=attributes)
        return rtnval


__all__ = ["RpApplyStages", "pod_status_attributes"]
