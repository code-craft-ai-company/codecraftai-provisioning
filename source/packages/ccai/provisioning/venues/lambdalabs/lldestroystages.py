"""
    .. module:: lldestroystages
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: LlDestroyStages — terminates instances and de-registers VPN
               devices for the Lambda Labs venue provisioner.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional

from ccai.provisioning.venues.vpncleanup import (
    deregister_devices_by_hostname
)

from ccai.provisioning.venues.destroysweep import DestroySweep
from ccai.provisioning.venues.lambdalabs.llnaming import (
    instance_name_for, legacy_instance_name_for
)
from ccai.provisioning.venues.lambdalabs.llownership import (
    match_run_records
)
from ccai.provisioning.venues.lambdalabs.llsidecartag import LlSidecarTag
from ccai.provisioning.venues.lambdalabs.lambdalabsspec import (
    LambdalabsSpec
)


class LlDestroyStages:
    """
        The Lambda Labs destroy stages.

        Destroy terminates every instance whose venue-side name matches
        the run, deletes 1-click clusters, and — for any VPN-joined
        instance — invokes ``IVPNControlPlane.delete_device`` so the VPN
        control plane does not accumulate stale device registrations.
        Lambda Labs manages file-system lifecycle outside this provisioner,
        so file systems are detached (left in place), never deleted.
    """

    def __init__(self, *, client: Any, output_root: str = ".output"
                 ) -> None:
        """
            Construct an LlDestroyStages.

            :param client: The Lambda Labs interop client.
            :param output_root: The output root holding the run's sidecar
                tag store (the instance ids the run created).
        """
        self._client = client
        self._output_root = output_root
        return

    def destroy(self, *, spec: Optional[LambdalabsSpec], run_id: str,
                vpn_records: List[Dict[str, Any]],
                vpn_control_plane: Optional[Any], aspects: Any) -> None:
        """
            Terminate run-owned instances and clean up VPN devices.

            Ownership: the run-scoped name of a declared instance, or a
            legacy ``<name>-<run-id[:8]>`` name / any record (no spec) whose
            id the run's sidecar recorded at apply.  A bare name suffix is
            never trusted: runs sharing a run-id prefix share it.

            :param spec: The :class:`LambdalabsSpec`, or ``None`` when
                destroying from a persisted run id.
            :param run_id: The provisioning run id.
            :param vpn_records: The VPN-device records captured at apply.
            :param vpn_control_plane: Optional ``IVPNControlPlane`` impl.
            :param aspects: Behaviour control for the interop client.

            :returns: ``None``.

            :raises: ProvisioningDestroyError after the sweep when a
                terminate or cluster delete failed (D42 P3).
        """
        sweep = DestroySweep(venue_name="lambdalabs")
        recorded_ids = set(LlSidecarTag(
            runid=run_id, output_root=self._output_root).all_instance_ids())

        live_instances = self._client.list_instances(aspects=aspects)
        instance_matches = match_run_records(
            spec=spec, run_id=run_id, records=live_instances,
            recorded_ids=recorded_ids)
        terminate_ids = [match.record.identifier
                         for match in instance_matches]
        if len(terminate_ids) > 0:
            sweep.run(step="terminate instances {}".format(
                          ", ".join(terminate_ids)),
                      func=lambda: self._client.terminate_instances(
                          instance_ids=terminate_ids, aspects=aspects))

        # Tear down any 1-click clusters owned by the run.
        live_clusters = self._client.list_clusters(aspects=aspects)
        cluster_matches = match_run_records(
            spec=spec, run_id=run_id, records=live_clusters,
            recorded_ids=recorded_ids)
        for match in cluster_matches:
            sweep.run(step="delete cluster {}".format(match.venue_name),
                      func=lambda cluster_id=match.record.identifier:
                          self._client.delete_cluster(
                              cluster_id=cluster_id, aspects=aspects))

        # De-register VPN devices durably: each VPN-joined instance joins the
        # tailnet under its venue-side name, recomputable from the spec here
        # (plus the legacy name of a legacy-named instance), and the real
        # device ids are resolved from the control plane.
        vpn_hostnames: List[str] = []
        if spec is not None:
            legacy_spec_names = set(
                match.spec_name for match in instance_matches + cluster_matches
                if match.legacy is True)
            for inst in spec.instances:
                if inst.vpn_join is None:
                    continue
                vpn_hostnames.append(
                    instance_name_for(spec_name=inst.name, run_id=run_id))
                if inst.name in legacy_spec_names:
                    vpn_hostnames.append(legacy_instance_name_for(
                        spec_name=inst.name, run_id=run_id))
        sweep.run(step="deregister VPN devices",
                  func=lambda: deregister_devices_by_hostname(
                      vpn_control_plane=vpn_control_plane,
                      hostnames=vpn_hostnames, aspects=aspects))

        sweep.raise_if_failed()
        return
