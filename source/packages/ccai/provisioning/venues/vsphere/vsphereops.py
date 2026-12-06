"""
    .. module:: vsphereops
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: VSphereOps — a thin facade over the ``codecraftai-interop-vsphere``
        ``VSphereClient`` exposing the exact operation surface the VSphere
        venue provisioner needs.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []



from typing import Any, Dict, List, Optional

from ccai.credentials.basiccredential import BasicCredential
from ccai.credentials.vspherecredential import VSphereCredential
from ccai.provisioning.venues.vsphere.vstagtranslator import RUN_ID_TAG_KEY


# The vCenter object type the run-ownership tag is attached to (MYT-427).
RUN_TAG_OBJECT_TYPE = "VirtualMachine"


def basic_credential_from_vsphere(*, credential: VSphereCredential
                                  ) -> BasicCredential:
    """
        Adapt a :class:`VSphereCredential` to the :class:`BasicCredential`
        the ``VSphereClient`` constructor requires.

        The interop client mints its own session token; it consumes a
        username + password.  When the venue credential carries only an
        SSO token, the token is supplied as the password so the client's
        session-mint flow can still proceed.

        :param credential: The VSphereCredential.

        :returns: A BasicCredential carrying the username and secret.
        :raises: ConfigurationError
    """
    if credential.password is not None and len(credential.password) > 0:
        secret = credential.password
    else:
        secret = credential.sso_token

    rtnval = BasicCredential(
        identifier=credential.identifier,
        categories=["basic"],
        username=credential.username,
        password=secret,
        role=credential.role,
    )
    return rtnval


def _placement_spec(*, target: Any) -> Any:
    """
        Translate a venue placement dict into a :class:`VmPlacementSpec`.

        :param target: A dict with any of ``datacenter`` / ``cluster`` /
            ``host`` / ``resource_pool`` / ``folder`` / ``datastore``, or an
            already-typed spec (returned unchanged).

        :returns: A :class:`VmPlacementSpec`.
    """
    if not isinstance(target, dict):
        rtnval = target
        return rtnval

    from ccai.restclient.vsphere.specs.vmplacement import VmPlacementSpec

    fields = {}
    for key in ("datacenter", "cluster", "host", "resource_pool", "folder",
                "datastore"):
        value = target.get(key, None)
        if value is not None:
            fields[key] = value
    rtnval = VmPlacementSpec(**fields)
    return rtnval


def _content_deploy_spec(*, deploy_spec: Any) -> Any:
    """
        Translate a venue deploy dict into a :class:`ContentDeploySpec`.

        :param deploy_spec: A dict carrying ``name`` (the target VM name), or
            an already-typed spec (returned unchanged).

        :returns: A :class:`ContentDeploySpec`.
    """
    if not isinstance(deploy_spec, dict):
        rtnval = deploy_spec
        return rtnval

    from ccai.restclient.vsphere.specs.contentdeploy import ContentDeploySpec

    rtnval = ContentDeploySpec(target_vm_name=deploy_spec["name"],
                               accept_all_eula=True)
    return rtnval


def _create_spec(*, spec: Any) -> Any:
    """
        Translate a venue create dict into a :class:`VmCreateSpec`.

        :param spec: A dict carrying ``name``, ``guest_os``, ``placement``,
            ``cpu``, ``memory``, ``disks`` and ``nics``, or an already-typed
            spec (returned unchanged).

        :returns: A :class:`VmCreateSpec`.
    """
    if not isinstance(spec, dict):
        rtnval = spec
        return rtnval

    from ccai.restclient.vsphere.specs.vmcreate import VmCreateSpec

    fields: Dict[str, Any] = {"name": spec["name"],
                              "guest_OS": spec["guest_os"]}
    placement = spec.get("placement", None)
    if placement is not None:
        fields["placement"] = _placement_spec(target=placement).to_dict()
    hardware: Dict[str, Any] = {}
    cpu = spec.get("cpu", None)
    if cpu is not None:
        hardware["cpu_count"] = cpu.get("count")
    memory = spec.get("memory", None)
    if memory is not None:
        hardware["memory_mib"] = memory.get("size_mib")
    if len(hardware) > 0:
        fields["hardware"] = hardware
    disks = spec.get("disks", None)
    if disks is not None:
        fields["storage"] = {"disks": list(disks)}
    nics = spec.get("nics", None)
    if nics is not None:
        fields["networks"] = list(nics)
    rtnval = VmCreateSpec(**fields)
    return rtnval


def _clone_spec(*, spec: Dict[str, Any]) -> Any:
    """
        Translate a venue create dict naming ``template_vm`` into a
        :class:`VmCloneSpec` (the template path clones the template).

        :param spec: The venue create dict.

        :returns: A :class:`VmCloneSpec`.
    """
    from ccai.restclient.vsphere.specs.vmclone import VmCloneSpec

    fields: Dict[str, Any] = {"source_vm_id": spec["template_vm"],
                              "target_name": spec["name"],
                              "power_on_after": False}
    placement = spec.get("placement", None)
    if placement is not None:
        fields["placement"] = _placement_spec(target=placement).to_dict()
    rtnval = VmCloneSpec(**fields)
    return rtnval


def _guest_customization_spec(*, spec: Any) -> Any:
    """
        Translate a venue guest-customization dict into a
        :class:`VmGuestCustomizationSpec`.

        :param spec: A dict of VmGuestCustomizationSpec fields, or an
            already-typed spec (returned unchanged).

        :returns: A :class:`VmGuestCustomizationSpec`.
    """
    if not isinstance(spec, dict):
        rtnval = spec
        return rtnval

    from ccai.restclient.vsphere.specs.vmguestcustomization import (
        VmGuestCustomizationSpec
    )

    fields: Dict[str, Any] = {}
    for key in ("hostname", "dns_servers", "dns_search", "network_configs",
                "ssh_authorized_keys", "run_command_scripts"):
        value = spec.get(key, None)
        if value is not None:
            fields[key] = value
    rtnval = VmGuestCustomizationSpec(**fields)
    return rtnval


class VSphereOps:
    """
        Facade over :class:`VSphereClient`.

        The VSphere venue provisioner depends only on this surface, never on
        the raw client.  Production code constructs a :class:`VSphereOps`
        from a live client; tests substitute a mock object exposing the same
        methods so no real vCenter is contacted.

        Every long-running vCenter operation returns a task handle; this
        facade awaits each handle through ``handle.wait(aspects=...)`` so the
        venue receives already-completed results and stays synchronous with
        respect to the ``Aspects`` model.
    """

    def __init__(self, *, client: Any) -> None:
        """
            Construct a VSphereOps facade.

            :param client: A VSphereClient (or compatible object) exposing
                           the ``Network``, ``Content``, ``Vm``, ``Guest``,
                           ``Datastore``, ``Inventory`` and ``Tagging`` api
                           groups.
        """
        self._client: Any = client
        return

    @staticmethod
    def _vsphere_aspects(*, aspects: Any) -> Any:
        """
            Adapt a provisioning-layer aspects object into the
            ``AspectsVSphere`` the interop client groups expect.

            The VSphere venue forwards a ``ProvisioningAspects``; the
            ``codecraftai-interop-vsphere`` client groups and task handles
            require an ``AspectsVSphere`` (timeout / interval field
            names differ).  When the interop package is unavailable
            (mock-backed tests substitute a plain object) the original
            aspects object is returned unchanged.

            :param aspects: A provisioning-layer aspects object.

            :returns: An ``AspectsVSphere`` or the original object.
        """
        try:
            from ccai.restclient.vsphere.aspectsvsphere import AspectsVSphere
        except ImportError:
            rtnval = aspects
            return rtnval

        rtnval = AspectsVSphere.from_aspects(aspects)
        return rtnval

    @property
    def client(self) -> Any:
        """
            Return the wrapped vSphere client.

            :returns: The wrapped client object.
        """
        rtnval = self._client
        return rtnval

    @classmethod
    def from_credential(cls, *, host: str, credential: VSphereCredential,
                        port: Optional[int] = None,
                        verify_certificate: bool = True) -> "VSphereOps":
        """
            Build a :class:`VSphereOps` from a :class:`VSphereCredential`.

            :param host: vCenter hostname or IP.
            :param credential: The VSphereCredential.
            :param port: Optional non-default vCenter port.
            :param verify_certificate: Verify the vCenter TLS certificate
                (default ``True``); ``False`` is the lab opt-out for a
                self-signed vCenter.

            :returns: A VSphereOps wrapping a freshly-constructed client.
        """
        from ccai.restclient.vsphere.vsphereclient import VSphereClient

        basic = basic_credential_from_vsphere(credential=credential)
        client = VSphereClient(host=host, credential=basic, port=port,
                               verify_certificate=verify_certificate)
        rtnval = cls(client=client)
        return rtnval

    # ------------------------------------------------------------------
    # Network — Distributed Virtual Switch + Port Group
    # ------------------------------------------------------------------

    def list_networks(self, *, aspects: Any) -> List[Any]:
        """
            List all networks (DVS / port groups) known to vCenter.

            :param aspects: Behaviour controls forwarded to the client.

            :returns: A list of network summary objects.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Network.list(aspects=vaspects)
        return rtnval

    def create_port_group(self, *, name: str, vlan_id: int,
                          switch: str, aspects: Any) -> Dict[str, Any]:
        """
            Create a distributed port group on the named switch.

            :param name: Port group name.
            :param vlan_id: VLAN id assigned to the port group.
            :param switch: Owning distributed virtual switch name.
            :param aspects: Behaviour controls.

            :returns: A dict describing the created port group.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Network.create_port_group(
            name=name, vlan_id=vlan_id, switch=switch, aspects=vaspects,
        )
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    def delete_port_group(self, *, network_id: str, aspects: Any) -> None:
        """
            Delete a distributed port group.

            :param network_id: Port group identifier.
            :param aspects: Behaviour controls.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Network.delete_port_group(
            network_id=network_id, aspects=vaspects,
        )
        self._wait(handle=handle, aspects=vaspects)
        return

    # ------------------------------------------------------------------
    # Content Library + image resolution
    # ------------------------------------------------------------------

    def find_library_item(self, *, name: str, tag: Optional[str],
                          library_ids: List[str], aspects: Any) -> Any:
        """
            Resolve a content-library item by name and optional tag.

            :param name: Library item display name.
            :param tag: Optional tag the item must carry.
            :param library_ids: Content-library search scope.
            :param aspects: Behaviour controls.

            :returns: A library item summary object.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Content.find_item(
            name=name, tag=tag, all_library_ids=library_ids, aspects=vaspects,
        )
        return rtnval

    def deploy_library_item(self, *, item_id: str, target: Any,
                            deploy_spec: Any, aspects: Any) -> Dict[str, Any]:
        """
            Deploy a content-library OVF item, awaiting the deploy task.

            The venue stages describe the deploy with plain dicts
            (``target``: ``folder`` / ``cluster`` / ``datastore``;
            ``deploy_spec``: ``name``); they are translated here into the
            :class:`VmPlacementSpec` / :class:`ContentDeploySpec` the
            restclient requires.  Typed specs are passed through.

            :param item_id: Library item identifier.
            :param target: A placement spec (dict or VmPlacementSpec).
            :param deploy_spec: A content-deploy spec (dict or
                ContentDeploySpec).
            :param aspects: Behaviour controls.

            :returns: The completed task result payload; ``resource_id`` is
                the deployed VM id.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Content.deploy_ovf_item(
            item_id=item_id, target=_placement_spec(target=target),
            deploy_spec=_content_deploy_spec(deploy_spec=deploy_spec),
            aspects=vaspects,
        )
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    def find_template_vm(self, *, name: str, folder: Optional[str],
                         aspects: Any) -> Any:
        """
            Resolve a VM template by name in the configured template folder.

            :param name: Template VM name.
            :param folder: Optional folder scope (informational).
            :param aspects: Behaviour controls.

            :returns: A virtual machine summary object.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Inventory.find_vm_by_name(
            name=name, aspects=vaspects,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Datastore selection
    # ------------------------------------------------------------------

    def find_datastore_with_free_gb(self, *, min_free_gb: float,
                                    aspects: Any) -> Any:
        """
            Pick the least-loaded datastore meeting the free-space ask.

            :param min_free_gb: Minimum required free space in GB.
            :param aspects: Behaviour controls.

            :returns: A datastore summary object.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Inventory.find_datastore_with_free_gb(
            min_free_gb=min_free_gb, aspects=vaspects,
        )
        return rtnval

    # ------------------------------------------------------------------
    # VM lifecycle
    # ------------------------------------------------------------------

    def list_vms(self, *, aspects: Any) -> List[Any]:
        """
            List VMs known to vCenter.

            :param aspects: Behaviour controls.

            :returns: A list of virtual machine summary objects.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Vm.list(aspects=vaspects)
        return rtnval

    def create_vm(self, *, spec: Any, aspects: Any) -> Dict[str, Any]:
        """
            Create a VM, awaiting the create task.

            The venue stages describe the VM with a plain dict (``name``,
            ``guest_os``, ``placement``, ``cpu``, ``memory``, ``disks``,
            ``nics`` and, for the template path, ``template_vm``).  A dict
            naming ``template_vm`` is realised as a clone of that template
            (:class:`VmCloneSpec`); any other dict becomes a
            :class:`VmCreateSpec`.  Typed specs are passed through.

            :param spec: The create description (dict, VmCreateSpec or
                VmCloneSpec).
            :param aspects: Behaviour controls.

            :returns: The completed task result payload; ``resource_id`` is
                the new VM id.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        if isinstance(spec, dict) and spec.get("template_vm") is not None:
            handle = self._client.Vm.clone(spec=_clone_spec(spec=spec),
                                           aspects=vaspects)
        else:
            handle = self._client.Vm.create(spec=_create_spec(spec=spec),
                                            aspects=vaspects)
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    def delete_vm(self, *, vm_id: str, aspects: Any) -> None:
        """
            Delete a VM.

            :param vm_id: VM identifier.
            :param aspects: Behaviour controls.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        self._client.Vm.delete(id=vm_id, aspects=vaspects)
        return

    def power(self, *, vm_id: str, action: str, aspects: Any) -> Dict[str, Any]:
        """
            Apply a power action to a VM, awaiting the power task.

            :param vm_id: VM identifier.
            :param action: Power action, e.g. ``start`` or ``stop`` (a vCenter
                REST token or a :class:`VmPowerAction` value).
            :param aspects: Behaviour controls.

            :returns: The completed task result payload.
        """
        from ccai.restclient.vsphere.specs.vmpoweraction import (
            VmPowerActionSpec
        )

        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Vm.power(vm_id=vm_id,
                                       spec=VmPowerActionSpec(action=action),
                                       aspects=vaspects)
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    def attach_disk(self, *, vm_id: str, datastore_id: str,
                    size_gb: int, aspects: Any) -> Dict[str, Any]:
        """
            Attach a virtual disk to a VM on the chosen datastore.

            :param vm_id: VM identifier.
            :param datastore_id: Datastore the disk is created on.
            :param size_gb: Disk size in gigabytes.
            :param aspects: Behaviour controls.

            :returns: A dict describing the attached disk.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Vm.attach_disk(
            vm_id=vm_id, datastore_id=datastore_id, size_gb=size_gb,
            aspects=vaspects,
        )
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    def apply_guest_customization(self, *, vm_id: str, spec: Any,
                                  guest_os_family: str,
                                  aspects: Any) -> Dict[str, Any]:
        """
            Apply a guest-customization spec to a VM, awaiting the task.

            :param vm_id: VM identifier.
            :param spec: A :class:`VmGuestCustomizationSpec`, or a dict of
                its fields (``hostname``, ``ssh_authorized_keys``,
                ``run_command_scripts``, ``dns_servers``, ``dns_search``,
                ``network_configs``).
            :param guest_os_family: ``linux`` or ``windows``.
            :param aspects: Behaviour controls.

            :returns: The completed task result payload.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        handle = self._client.Guest.apply_guest_customization_spec(
            vm=vm_id, spec=_guest_customization_spec(spec=spec),
            guest_os_family=guest_os_family,
            aspects=vaspects,
        )
        rtnval = self._wait(handle=handle, aspects=vaspects)
        return rtnval

    # ------------------------------------------------------------------
    # Tagging — run ownership (MYT-427)
    # ------------------------------------------------------------------

    def ensure_run_tag(self, *, run_id: str, aspects: Any) -> str:
        """
            Ensure the run-ownership category and the run's tag exist.

            The category ``codecraftai-run-id`` (cardinality ``SINGLE``,
            attachable to ``VirtualMachine`` only) holds one tag per run,
            named after the run id.  Both calls are idempotent and tolerate
            a concurrent create, so re-running apply, or two runs creating
            the shared category at once, is safe.

            :param run_id: Run identifier (the tag name).
            :param aspects: Behaviour controls.

            :returns: The run tag's identifier.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        category_id = self._client.Tagging.ensure_category(
            name=RUN_ID_TAG_KEY,
            description=("Provisioning run that created the object "
                         "(codecraftai-provisioning)."),
            cardinality="SINGLE",
            associable_types=[RUN_TAG_OBJECT_TYPE],
            aspects=vaspects,
        )
        rtnval = self._client.Tagging.ensure_tag(
            category_id_or_name=category_id, name=run_id,
            description="VMs created by provisioning run {}".format(run_id),
            aspects=vaspects,
        )
        return rtnval

    def find_run_tag(self, *, run_id: str, aspects: Any) -> Optional[str]:
        """
            Look up the run's tag without creating anything.

            :param run_id: Run identifier (the tag name).
            :param aspects: Behaviour controls.

            :returns: The tag identifier, or None when the category or the
                tag does not exist (the run tagged nothing).
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        rtnval = self._client.Tagging.find_tag(
            category_id_or_name=RUN_ID_TAG_KEY, name=run_id,
            aspects=vaspects,
        )
        return rtnval

    def attach_run_tag(self, *, tag_id: str, vm_id: str,
                       aspects: Any) -> None:
        """
            Attach the run tag to a VM.

            :param tag_id: The run tag's identifier.
            :param vm_id: VM identifier.
            :param aspects: Behaviour controls.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        self._client.Tagging.attach_tag(
            tag_id=tag_id, object_type=RUN_TAG_OBJECT_TYPE, object_id=vm_id,
            aspects=vaspects,
        )
        return

    def list_tagged_vm_ids(self, *, tag_id: str, aspects: Any) -> List[str]:
        """
            List the ids of the VMs carrying a tag.

            :param tag_id: Tag identifier.
            :param aspects: Behaviour controls.

            :returns: VM identifiers (objects of other types are left out).
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        attached = self._client.Tagging.list_attached_objects(
            tag_id=tag_id, aspects=vaspects,
        )
        rtnval: List[str] = []
        for entry in attached:
            if entry.get("type", None) == RUN_TAG_OBJECT_TYPE:
                rtnval.append(entry["id"])
        return rtnval

    def delete_tag(self, *, tag_id: str, aspects: Any) -> None:
        """
            Delete a tag (vCenter drops its associations).

            :param tag_id: Tag identifier.
            :param aspects: Behaviour controls.
        """
        vaspects = self._vsphere_aspects(aspects=aspects)
        self._client.Tagging.delete_tag(tag_id=tag_id, aspects=vaspects)
        return

    # ------------------------------------------------------------------
    # Internal — task awaiting
    # ------------------------------------------------------------------

    @staticmethod
    def _wait(*, handle: Any, aspects: Any) -> Dict[str, Any]:
        """
            Await a vCenter task handle and return its result payload.

            Tolerates ``None`` handles (operations that complete
            synchronously) and handles whose ``wait`` returns either a
            dict or a result object.  restclient-vsphere 1.3 returns a
            ``TaskResult`` whose ``payload`` is the created resource id
            (the handle's ``resource_id`` carries it too).

            :param handle: A VSphereTaskHandle or None.
            :param aspects: Behaviour controls forwarded to ``wait``.

            :returns: A dict result payload (possibly empty); a created
                resource id is under ``resource_id``.
        """
        if handle is None:
            rtnval: Dict[str, Any] = {}
            return rtnval

        result = handle.wait(aspects=aspects)
        if isinstance(result, dict):
            rtnval = result
            return rtnval

        payload = getattr(result, "payload", None)
        if isinstance(payload, dict):
            rtnval = payload
            return rtnval
        if isinstance(payload, str) and len(payload) > 0:
            rtnval = {"resource_id": payload}
            return rtnval

        legacy_payload = getattr(result, "result", None)
        if isinstance(legacy_payload, dict):
            rtnval = legacy_payload
            return rtnval

        for source in (result, handle):
            resource_id = getattr(source, "resource_id", None)
            if isinstance(resource_id, str) and len(resource_id) > 0:
                rtnval = {"resource_id": resource_id}
                return rtnval

        rtnval = {}
        return rtnval
