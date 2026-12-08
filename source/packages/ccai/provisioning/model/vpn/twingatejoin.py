"""
    .. module:: twingatejoin
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Twingate connector joins (D80): validation of the join spec,
        just-in-time connector creation through the Twingate Admin API, the
        per-run record of what was created, and destroy-time cleanup.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    A Twingate join does not mint a key.  For each joining instance the run
    makes sure the join's Remote Network exists (creating it when missing),
    creates a Connector in it, generates the Connector's access and refresh
    tokens, and the cloud-init renderer installs the Connector with them.
    Destroy deletes the run's Connectors and, when this run created it and it
    is empty, the Remote Network.

    The Admin API operations used (https://www.twingate.com/docs/api):
    query ``remoteNetwork(name:)``, mutations ``remoteNetworkCreate``,
    ``connectorCreate(remoteNetworkId:, name:)``,
    ``connectorGenerateTokens(connectorId:)``, ``connectorDelete(id:)`` and
    ``remoteNetworkDelete(id:)``, the ``RemoteNetwork.connectors`` and
    ``RemoteNetwork.resources`` connections.  The venue's
    ``vpn_control_plane`` is expected to be a
    ``ccai.restclient.twingate.TwingateClient`` (1.4.0 or newer), used through
    its ``remote_networks`` / ``connectors`` api groups and ``network_slug``.
    Provisioning does not import it: any object with that surface works, and
    a control plane without it is a :class:`ConfigurationError`.

    Tokens never leave this module except inside :class:`TwingateConnectorTokens`
    (whose ``repr`` hides them) handed to the cloud-init renderer; they are
    never logged and never part of an error message.

    Connector names are rendered from ``vpn_join.hostname_template`` with
    ``{name}``, ``{instance_name}`` and ``{run_id}`` (``{index}`` is refused
    for Twingate joins), so a destroy in a fresh process recomputes them from
    the spec and the run id, exactly like the Tailscale device cleanup.  The
    template must contain ``{run_id}`` so one run never touches another run's
    connectors, and ``{name}`` (or ``{instance_name}``) so every instance gets
    its own connector: tokens cannot be shared, and generating them again
    invalidates the earlier pair.  The run's record is rebuilt from the saved
    apply result (``vpn_connector`` / ``vpn_remote_network`` entries) for a
    destroy or re-apply in another process.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import logging
import os
import re
import threading
import weakref

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from ccai.errors.exceptions import ConfigurationError

from ccai.provisioning.model.cloud.imagefamily import (
    ImageFamily, normalize_family
)
from ccai.provisioning.model.cloud.provisionedresource import (
    ProvisionedResource
)
from ccai.provisioning.model.vpn.hostnametemplate import render_hostname


logger = logging.getLogger(__name__)


#: Resource kinds recorded in an apply result for the Twingate objects a run
#: created.  They live in the Twingate control plane, not in the venue, so a
#: venue inventory never lists them.
TWINGATE_CONNECTOR_KIND = "vpn_connector"
TWINGATE_REMOTE_NETWORK_KIND = "vpn_remote_network"
CONTROL_PLANE_RESOURCE_KINDS = frozenset({TWINGATE_CONNECTOR_KIND,
                                          TWINGATE_REMOTE_NETWORK_KIND})

#: The restclient-twingate release that offers every operation used here.
REQUIRED_TWINGATE_CLIENT = "codecraftai-restclient-twingate>=1.4.0"

#: ``(api group, method)`` pairs the control plane must offer.
_REQUIRED_OPERATIONS = (
    ("remote_networks", "get_by_name"),
    ("remote_networks", "create"),
    ("remote_networks", "delete"),
    ("remote_networks", "iter_connectors"),
    ("remote_networks", "has_resources"),
    ("connectors", "create"),
    ("connectors", "generate_tokens"),
    ("connectors", "delete"),
)

#: Hostname-template tokens a Twingate connector name may use.
_TWINGATE_NAME_TOKENS = ("name", "instance_name", "run_id")

#: At least one of these must appear, so every instance gets its own
#: connector (connector tokens cannot be shared between hosts, and generating
#: tokens again invalidates the earlier pair).
_PER_INSTANCE_TOKENS = ("name", "instance_name")

#: The run id used to check connector names before the run id is known (the
#: engine mints UUID4 run ids, 36 characters).
_SAMPLE_RUN_ID = "00000000-0000-4000-8000-000000000000"

_TEMPLATE_TOKEN_RE = re.compile(r"\{([^{}]*)\}")
_DNS_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")

#: Twingate's connector setup script (https://binaries.twingate.com/connector/
#: setup.sh) installs the package with ``apt-get`` or ``dnf`` and exits
#: "not supported" otherwise.  Families whose releases before these major
#: versions have only yum: RHEL 7 / CentOS 7 and Amazon Linux 2.
_DNF_MIN_MAJOR = {
    ImageFamily.RHEL: 8,
    ImageFamily.ROCKY: 8,
    ImageFamily.ALMALINUX: 8,
    ImageFamily.AMAZON_LINUX: 2023,
}
_APT_OR_DNF_FAMILIES = frozenset({ImageFamily.UBUNTU, ImageFamily.DEBIAN,
                                  ImageFamily.FEDORA}) | frozenset(_DNF_MIN_MAJOR)


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def is_twingate_join(*, instance: Any) -> bool:
    """
        Whether an instance joins through Twingate.

        :param instance: A CloudInstance (anything with ``vpn_join``).

        :returns: True for a ``vpn_join`` with provider ``twingate``.
    """
    vpn_join = getattr(instance, "vpn_join", None)
    rtnval = vpn_join is not None and getattr(vpn_join, "provider", None) == "twingate"
    return rtnval


def twingate_join_problems(*, instance: Any) -> List[str]:
    """
        List what is wrong with an instance's Twingate join, each problem
        naming the offending field.

        Refused, with the reason:

        - no ``vpn_join.network``: the connector must be created in a named
          Remote Network;
        - a ``vpn_join.hostname_template`` without ``{run_id}``, without a
          per-instance token (``{name}`` / ``{instance_name}``), with
          ``{index}`` or another unknown token, or rendering to an invalid DNS
          name: the connector is named from the template, every instance needs
          its own connector, and destroy finds this run's connectors by name;
        - ``vpn_join.advertise_tags`` / ``vpn_join.advertise_routes``: Twingate
          connectors carry neither (networks are published as Resources);
        - ``vpn_join.connector_token_credential``: the run creates the
          connector and generates its tokens, stored tokens are not used;
        - a Windows image: Twingate connectors run on Linux only
          (https://www.twingate.com/docs/connectors-on-linux lists the
          supported Linux distributions; the other deployment targets are
          Docker, Kubernetes and cloud images);
        - a Linux image without ``apt-get`` or ``dnf`` (RHEL 7 and Amazon
          Linux 2 have only yum): Twingate's setup script cannot install the
          connector there.  The check uses the declared ``image.family`` and
          ``image.version``; a custom image that declares a family it does
          not match cannot be detected (see the cloud-init-injection spec).

        :param instance: A CloudInstance with a Twingate ``vpn_join``.

        :returns: The problems (empty when the join can be provisioned).
    """
    problems: List[str] = []
    vpn_join = getattr(instance, "vpn_join", None)
    if vpn_join is None:
        return problems

    network = getattr(vpn_join, "network", None)
    if network is None or len(str(network).strip()) == 0:
        problems.append("vpn_join.network must name the Twingate Remote Network "
                        "the connector joins (it is created when it does not "
                        "exist).")

    template = getattr(vpn_join, "hostname_template", "") or ""
    problems.extend(_connector_name_template_problems(
        template=template, instance_name=getattr(instance, "name", "")))

    tags = getattr(vpn_join, "advertise_tags", None)
    if tags is not None and len(tags) > 0:
        problems.append("vpn_join.advertise_tags has no Twingate equivalent "
                        "(connectors carry no tags); remove it.")

    routes = getattr(vpn_join, "advertise_routes", None)
    if routes is not None and len(routes) > 0:
        problems.append("vpn_join.advertise_routes has no Twingate equivalent: "
                        "Twingate publishes networks as Resources, not as "
                        "connector routes; remove it.")

    if getattr(vpn_join, "connector_token_credential", None) is not None:
        problems.append("vpn_join.connector_token_credential is not used: the "
                        "run creates the connector and generates its tokens "
                        "through the Twingate Admin API; remove it.")

    problems.extend(_connector_image_problems(
        image=getattr(instance, "image", None)))

    rtnval = problems
    return rtnval


def _connector_name_template_problems(*, template: str,
                                      instance_name: str) -> List[str]:
    """
        Check a connector-name template without rendering it through
        :func:`render_hostname` (which raises): tokens, the per-instance
        token, and the DNS validity of a sample name.

        :param template: ``vpn_join.hostname_template``.
        :param instance_name: The instance's name.

        :returns: The problems.
    """
    problems: List[str] = []
    tokens = _TEMPLATE_TOKEN_RE.findall(template)
    if "run_id" not in tokens:
        problems.append("vpn_join.hostname_template must contain {run_id}: the "
                        "connector is named from it and destroy deletes this "
                        "run's connectors by that name.")
    if not any(token in tokens for token in _PER_INSTANCE_TOKENS):
        problems.append("vpn_join.hostname_template must contain {name} (or "
                        "{instance_name}): every instance needs its own "
                        "connector, because connector tokens cannot be shared "
                        "and generating them again invalidates the first "
                        "host's tokens.")
    if "index" in tokens:
        problems.append("vpn_join.hostname_template must not use {index} for a "
                        "Twingate join: the connector name must be recomputable "
                        "from the run id and the instance name.")
    unknown = sorted({token for token in tokens
                      if token not in _TWINGATE_NAME_TOKENS and token != "index"})
    if len(unknown) > 0:
        problems.append("vpn_join.hostname_template uses unknown token(s) {} "
                        "(allowed: {{name}}, {{instance_name}}, {{run_id}})."
                        .format(", ".join("{" + token + "}" for token in unknown)))
        return problems

    sample = sample_connector_name(template=template, instance_name=instance_name,
                                   run_id=_SAMPLE_RUN_ID)
    labels = sample.split(".")
    if (len(sample) == 0 or len(sample) > 253
            or any(_DNS_LABEL_RE.match(label) is None for label in labels)):
        problems.append("vpn_join.hostname_template renders {!r} for a 36-character "
                        "run id, which is not a valid DNS name (labels of 1-63 "
                        "letters, digits and dashes).".format(sample))
    rtnval = problems
    return rtnval


def sample_connector_name(*, template: str, instance_name: str,
                          run_id: str) -> str:
    """
        Render a connector name the way :func:`render_hostname` does
        (substitute, lower-case, ``_`` to ``-``) without validating it.

        :param template: ``vpn_join.hostname_template``.
        :param instance_name: The instance's name.
        :param run_id: The run id.

        :returns: The rendered name.
    """
    context = {"name": instance_name, "instance_name": instance_name,
               "run_id": run_id}

    def _sub(match: "re.Match[str]") -> str:
        rtnval = str(context.get(match.group(1), match.group(0)))
        return rtnval

    rtnval = _TEMPLATE_TOKEN_RE.sub(_sub, template).lower().replace("_", "-")
    return rtnval


def _major_version(*, version: Any) -> Optional[int]:
    """
        :param version: An image version string (``"8.9"``, ``"2023"``).

        :returns: Its leading integer, or None.
    """
    match = re.match(r"^\s*(\d+)", str(version or ""))
    rtnval = int(match.group(1)) if match is not None else None
    return rtnval


def _connector_image_problems(*, image: Any) -> List[str]:
    """
        Check that Twingate's setup script can install the connector on the
        image (Linux with ``apt-get`` or ``dnf``).

        :param image: The instance's CloudImage (or None).

        :returns: The problems.
    """
    problems: List[str] = []
    family = getattr(image, "family", None)
    if family is None:
        return problems
    resolved = normalize_family(value=family)
    if resolved == ImageFamily.WINDOWS_SERVER:
        problems.append("image.family {!r}: Twingate connectors run on Linux "
                        "only.".format(family))
        return problems
    if resolved not in _APT_OR_DNF_FAMILIES:
        problems.append("image.family {!r}: Twingate's connector setup script "
                        "installs with apt-get or dnf only.".format(family))
        return problems
    minimum = _DNF_MIN_MAJOR.get(resolved, None)
    major = _major_version(version=getattr(image, "version", None))
    if minimum is not None and major is not None and major < minimum:
        problems.append("image {} {}: Twingate's connector setup script needs "
                        "apt-get or dnf, and this release has only yum (use "
                        "{} {} or newer).".format(resolved.value,
                                                 getattr(image, "version", ""),
                                                 resolved.value, minimum))
    rtnval = problems
    return rtnval


def twingate_run_problems(*, instances: Iterable[Any],
                          run_id: Optional[str] = None) -> List[Dict[str, str]]:
    """
        Problems across one run's Twingate joins: two instances whose
        connector names would be the same (they would share one connector,
        and the second token generation would cut off the first host).

        :param instances: The run's (or venue's) CloudInstances.
        :param run_id: The run id, when known.

        :returns: ``{"resource", "error"}`` records, one per clashing name.
    """
    sample_run_id = run_id if run_id is not None else _SAMPLE_RUN_ID
    by_name: Dict[str, List[str]] = {}
    for instance in instances or []:
        if not is_twingate_join(instance=instance):
            continue
        template = getattr(instance.vpn_join, "hostname_template", "") or ""
        name = sample_connector_name(template=template,
                                     instance_name=getattr(instance, "name", ""),
                                     run_id=sample_run_id)
        by_name.setdefault(name, []).append(getattr(instance, "name", "<unnamed>"))

    rtnval: List[Dict[str, str]] = []
    for name in sorted(by_name.keys()):
        owners = by_name[name]
        if len(owners) < 2:
            continue
        rtnval.append({
            "resource": ", ".join(owners),
            "error": ("A Twingate vpn_join cannot be provisioned: instances {} "
                      "render the same connector name {!r} from "
                      "vpn_join.hostname_template; each instance needs its own "
                      "connector (use {{name}} in the template)."
                      .format(", ".join(owners), name)),
        })
    return rtnval


def twingate_control_plane_problems(*, vpn_control_plane: Any) -> List[str]:
    """
        List the Twingate operations a control plane lacks.

        :param vpn_control_plane: The venue's ``vpn_control_plane``.

        :returns: The missing operations (empty when every one is there).
    """
    missing: List[str] = []
    if vpn_control_plane is None:
        missing.append("no vpn_control_plane is configured")
        return missing

    for group_name, method_name in _REQUIRED_OPERATIONS:
        group = getattr(vpn_control_plane, group_name, None)
        method = getattr(group, method_name, None) if group is not None else None
        if method is None or not callable(method):
            missing.append("{}.{}".format(group_name, method_name))

    slug = getattr(vpn_control_plane, "network_slug", None)
    if not isinstance(slug, str) or len(slug) == 0:
        missing.append("network_slug")

    rtnval = missing
    return rtnval


def require_twingate_control_plane(*, vpn_control_plane: Any,
                                   instance_name: str) -> None:
    """
        Raise unless the control plane offers every Twingate operation.

        :param vpn_control_plane: The venue's ``vpn_control_plane``.
        :param instance_name: The joining instance, for the message.

        :raises: ConfigurationError naming the missing operations.
    """
    missing = twingate_control_plane_problems(vpn_control_plane=vpn_control_plane)
    if len(missing) > 0:
        err_msg_lines = ["A Twingate vpn_join needs a Twingate Admin API control "
                         "plane ({}).".format(REQUIRED_TWINGATE_CLIENT)]
        err_msg_lines.append("INSTANCE: {}".format(instance_name))
        err_msg_lines.append("CONTROL PLANE: {}".format(
            type(vpn_control_plane).__name__))
        err_msg_lines.append("MISSING: {}".format(", ".join(missing)))
        err_msg = os.linesep.join(err_msg_lines)
        raise ConfigurationError(err_msg)
    return


def is_twingate_control_plane(*, vpn_control_plane: Any) -> bool:
    """
        Whether a control plane has the Twingate api-group surface.

        :param vpn_control_plane: Any ``IVPNControlPlane``.

        :returns: True when it offers ``connectors`` and ``remote_networks``.
    """
    rtnval = (vpn_control_plane is not None
              and getattr(vpn_control_plane, "connectors", None) is not None
              and getattr(vpn_control_plane, "remote_networks", None) is not None)
    return rtnval


def render_connector_name(*, instance: Any, run_id: str) -> str:
    """
        Render the connector name of a Twingate-joined instance.

        :param instance: A CloudInstance with a Twingate ``vpn_join``.
        :param run_id: The provisioning run id.

        :returns: The DNS-normalised connector name.

        :raises: SchemaSemanticError on an unknown template token or an
                 invalid result.
    """
    context: Dict[str, Any] = {"name": instance.name,
                               "instance_name": instance.name,
                               "run_id": run_id}
    rtnval = render_hostname(template=instance.vpn_join.hostname_template,
                             context=context)
    return rtnval


def control_plane_call_kwargs(*, aspects: Any) -> Dict[str, Any]:
    """
        The ``aspects`` keyword for a control-plane call (D31).

        A REST aspects object (one with ``action_pattern``, like
        ``AspectsTwingate``) is passed through so the caller keeps control of
        retries and timeouts.  The venue's ``ProvisioningAspects`` is not REST
        aspects; it is not forwarded and the client's defaults apply (which
        never re-send a delivered mutation).

        :param aspects: Whatever the venue received.

        :returns: ``{"aspects": aspects}`` or ``{}``.
    """
    rtnval: Dict[str, Any] = {}
    if aspects is not None and hasattr(aspects, "action_pattern"):
        rtnval["aspects"] = aspects
    return rtnval


# ----------------------------------------------------------------------
# Records
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class TwingateConnectorTokens:
    """
        The settings a connector reads (``TWINGATE_NETWORK``,
        ``TWINGATE_ACCESS_TOKEN``, ``TWINGATE_REFRESH_TOKEN``).

        :param network: The Twingate network (tenant) name.
        :param access_token: The connector's access token.
        :param refresh_token: The connector's refresh token.
    """
    network: str
    access_token: str
    refresh_token: str

    def __repr__(self) -> str:
        """
            Never let a token into a log line or an exception message.
        """
        rtnval = ("TwingateConnectorTokens(network={!r}, access_token='***', "
                  "refresh_token='***')").format(self.network)
        return rtnval


@dataclass
class TwingateConnectorRecord:
    """
        One connector this run created or adopted.

        :param instance_name: The joining instance.
        :param connector_name: The connector's name.
        :param connector_id: The Twingate connector id.
        :param remote_network_id: The Remote Network id.
        :param remote_network_name: The Remote Network name.
    """
    instance_name: str
    connector_name: str
    connector_id: str
    remote_network_id: str
    remote_network_name: str


@dataclass
class TwingateRemoteNetworkRecord:
    """
        A Remote Network this run uses.

        :param remote_network_id: The Twingate Remote Network id.
        :param name: The Remote Network name.
        :param created_by_run: Whether this run created it (only then may
                               destroy delete it).
    """
    remote_network_id: str
    name: str
    created_by_run: bool


class TwingateJoinLedger:
    """
        What one run created in one Twingate control plane.  The apply result
        carries it (:meth:`to_resources`); destroy in the same process uses
        the recorded ids, and a fresh process recomputes the connector names.
    """

    def __init__(self, *, run_id: str) -> None:
        """
            :param run_id: The provisioning run id.
        """
        self.run_id: str = run_id
        self.lock = threading.RLock()
        self.remote_networks: Dict[str, TwingateRemoteNetworkRecord] = {}
        self.connectors: Dict[str, TwingateConnectorRecord] = {}
        return

    def to_resources(self) -> List[ProvisionedResource]:
        """
            The ledger as apply-result entries (no secrets in them).

            :returns: One ``vpn_connector`` per connector and one
                      ``vpn_remote_network`` per Remote Network the run
                      created.
        """
        rtnval: List[ProvisionedResource] = []
        with self.lock:
            for record in self.remote_networks.values():
                if record.created_by_run is not True:
                    continue
                rtnval.append(ProvisionedResource(
                    kind=TWINGATE_REMOTE_NETWORK_KIND, name=record.name,
                    venue_id=record.remote_network_id,
                    attributes={"provider": "twingate",
                                "created_by_run": True,
                                "run_id": self.run_id}))
            for record in self.connectors.values():
                rtnval.append(ProvisionedResource(
                    kind=TWINGATE_CONNECTOR_KIND, name=record.connector_name,
                    venue_id=record.connector_id,
                    attributes={"provider": "twingate",
                                "instance_name": record.instance_name,
                                "remote_network_id": record.remote_network_id,
                                "remote_network_name": record.remote_network_name,
                                "run_id": self.run_id}))
        return rtnval


class _LedgerRegistry:
    """
        Ledgers per (control plane, run id).  Keyed weakly by the control
        plane object so a ledger lives exactly as long as the client the
        venue holds for apply and destroy.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._weak: "weakref.WeakKeyDictionary[Any, Dict[str, TwingateJoinLedger]]" = (
            weakref.WeakKeyDictionary())
        self._strong: Dict[int, Any] = {}
        return

    def _table(self, *, control_plane: Any, create: bool) -> Optional[Dict[str, TwingateJoinLedger]]:
        try:
            table = self._weak.get(control_plane, None)
            if table is None and create:
                table = {}
                self._weak[control_plane] = table
        except TypeError:
            # Not weak-referenceable: keep it alive with its ledgers.
            entry = self._strong.get(id(control_plane), None)
            table = entry[1] if entry is not None else None
            if table is None and create:
                table = {}
                self._strong[id(control_plane)] = (control_plane, table)
        return table

    def get(self, *, control_plane: Any, run_id: str,
            create: bool) -> Optional[TwingateJoinLedger]:
        """
            :param control_plane: The control plane.
            :param run_id: The run id.
            :param create: Create the ledger when there is none.

            :returns: The ledger, or None (``create=False`` and none exists).
        """
        with self._lock:
            table = self._table(control_plane=control_plane, create=create)
            if table is None:
                rtnval: Optional[TwingateJoinLedger] = None
                return rtnval
            ledger = table.get(run_id, None)
            if ledger is None and create:
                ledger = TwingateJoinLedger(run_id=run_id)
                table[run_id] = ledger
        rtnval = ledger
        return rtnval


_LEDGERS = _LedgerRegistry()


def twingate_ledger(*, vpn_control_plane: Any, run_id: str,
                    create: bool = False) -> Optional[TwingateJoinLedger]:
    """
        The ledger of one run in one control plane.

        :param vpn_control_plane: The control plane.
        :param run_id: The run id.
        :param create: Create it when missing.

        :returns: The ledger, or None.
    """
    rtnval = _LEDGERS.get(control_plane=vpn_control_plane, run_id=run_id,
                          create=create)
    return rtnval


def twingate_join_resources(*, vpn_control_plane: Any,
                            run_id: str) -> List[ProvisionedResource]:
    """
        The apply-result entries for what a run created in a control plane.

        :param vpn_control_plane: The control plane.
        :param run_id: The run id.

        :returns: The entries (empty when nothing was created).
    """
    ledger = twingate_ledger(vpn_control_plane=vpn_control_plane, run_id=run_id)
    rtnval: List[ProvisionedResource] = []
    if ledger is not None:
        rtnval = ledger.to_resources()
    return rtnval


def _entry_field(entry: Any, name: str) -> Any:
    if isinstance(entry, dict):
        rtnval = entry.get(name, None)
    else:
        rtnval = getattr(entry, name, None)
    return rtnval


def restore_twingate_ledger(*, vpn_control_plane: Any, run_id: str,
                            entries: Iterable[Any]) -> int:
    """
        Rebuild a run's Twingate record from the ``vpn_connector`` /
        ``vpn_remote_network`` entries an earlier apply saved (``result.yaml``
        or the run's ownership record), so a destroy or re-apply in a fresh
        process knows the connector ids and which Remote Networks the run
        created.  Records already in memory win.

        :param vpn_control_plane: The control plane.
        :param run_id: The run id.
        :param entries: Saved apply-result entries (dicts or
                        ProvisionedResource); other kinds are ignored.

        :returns: The number of records added.
    """
    added = 0
    wanted = [entry for entry in entries or []
              if _entry_field(entry, "kind") in CONTROL_PLANE_RESOURCE_KINDS]
    if len(wanted) == 0:
        return added
    ledger = twingate_ledger(vpn_control_plane=vpn_control_plane, run_id=run_id,
                             create=True)
    with ledger.lock:
        for entry in wanted:
            attributes = _entry_field(entry, "attributes") or {}
            entry_run = attributes.get("run_id", None)
            if entry_run is not None and str(entry_run) != str(run_id):
                continue
            kind = _entry_field(entry, "kind")
            name = str(_entry_field(entry, "name") or "")
            object_id = str(_entry_field(entry, "venue_id") or "")
            if len(name) == 0 or len(object_id) == 0:
                continue
            if kind == TWINGATE_REMOTE_NETWORK_KIND:
                current = ledger.remote_networks.get(name, None)
                if current is None or current.created_by_run is not True:
                    ledger.remote_networks[name] = TwingateRemoteNetworkRecord(
                        remote_network_id=object_id, name=name,
                        created_by_run=bool(attributes.get("created_by_run", True)))
                    added += 1
                continue
            if name in ledger.connectors:
                continue
            network_name = str(attributes.get("remote_network_name", "") or "")
            network_id = str(attributes.get("remote_network_id", "") or "")
            ledger.connectors[name] = TwingateConnectorRecord(
                instance_name=str(attributes.get("instance_name", "") or ""),
                connector_name=name, connector_id=object_id,
                remote_network_id=network_id, remote_network_name=network_name)
            if len(network_name) > 0 and network_name not in ledger.remote_networks:
                ledger.remote_networks[network_name] = TwingateRemoteNetworkRecord(
                    remote_network_id=network_id, name=network_name,
                    created_by_run=False)
            added += 1
    rtnval = added
    return rtnval


def wanted_connector_names(*, instances: Iterable[Any],
                           run_id: str) -> Dict[str, str]:
    """
        The connector names a spec's Twingate joins produce.

        :param instances: CloudInstances.
        :param run_id: The run id.

        :returns: ``{connector name: remote network name}``.
    """
    rtnval: Dict[str, str] = {}
    for instance in instances or []:
        if not is_twingate_join(instance=instance):
            continue
        network = getattr(instance.vpn_join, "network", None)
        if network is None or len(str(network)) == 0:
            continue
        rtnval[render_connector_name(instance=instance, run_id=run_id)] = str(network)
    return rtnval


def reconcile_twingate_joins(*, vpn_control_plane: Any, instances: Iterable[Any],
                             run_id: str, aspects: Any, sweep: Any) -> List[str]:
    """
        On re-apply: delete this run's connectors whose instance left the spec
        (or no longer joins through Twingate), and Remote Networks the run
        created that no remaining join uses, once empty.  Every step is
        attempted; failures are recorded on ``sweep`` and the records stay,
        so a later destroy retries them.

        :param vpn_control_plane: The control plane.
        :param instances: The current spec's CloudInstances.
        :param run_id: The run id.
        :param aspects: The aspects the venue received.
        :param sweep: Anything with ``run`` / ``attempt`` (DestroySweep style).

        :returns: The ids of the connectors deleted.
    """
    deleted: List[str] = []
    ledger = twingate_ledger(vpn_control_plane=vpn_control_plane, run_id=run_id)
    if ledger is None:
        return deleted
    call_kwargs = control_plane_call_kwargs(aspects=aspects)
    wanted = wanted_connector_names(instances=instances, run_id=run_id)
    with ledger.lock:
        stale = [record for name, record in ledger.connectors.items()
                 if name not in wanted]
    for record in stale:
        ok = sweep.attempt(
            step="twingate connector {} (no longer in the spec)".format(
                record.connector_name),
            func=lambda connector_id=record.connector_id:
                vpn_control_plane.connectors.delete(connector_id=connector_id,
                                                    **call_kwargs))
        if ok is True:
            deleted.append(record.connector_id)
            with ledger.lock:
                ledger.connectors.pop(record.connector_name, None)
            logger.info("Deleted Twingate connector %r (id=%s): instance %s is "
                        "no longer a Twingate join of run %s.",
                        record.connector_name, record.connector_id,
                        record.instance_name, run_id)

    used_networks = set(wanted.values())
    with ledger.lock:
        unused = [record for name, record in ledger.remote_networks.items()
                  if record.created_by_run is True and name not in used_networks
                  and not any(c.remote_network_name == name
                              for c in ledger.connectors.values())]
    for rn_record in unused:
        _delete_remote_network_if_empty(vpn_control_plane=vpn_control_plane,
                                        ledger=ledger, rn_record=rn_record,
                                        sweep=sweep, call_kwargs=call_kwargs)
    rtnval = deleted
    return rtnval


# ----------------------------------------------------------------------
# Apply
# ----------------------------------------------------------------------


class TwingateConnectorKey(str):
    """
        What :func:`ccai.provisioning.venues.vpnauthkeys.mint_vpn_authkey`
        returns for a Twingate join, in place of a Tailscale auth key.

        The string value is a non-secret marker; nothing is created until the
        cloud-init renderer resolves the key (:meth:`resolve_twingate_connector`)
        while rendering the bootstrap of an instance it is about to create.
        A venue that skips an existing instance never renders it, so a
        re-apply neither creates a duplicate connector nor regenerates (and
        so invalidates) the tokens of a running one.
    """

    def __new__(cls, *, instance: Any, vpn_control_plane: Any, run_id: str,
                aspects: Any) -> "TwingateConnectorKey":
        """
            :param instance: The joining CloudInstance.
            :param vpn_control_plane: The Twingate control plane.
            :param run_id: The provisioning run id.
            :param aspects: The aspects the venue received.
        """
        marker = "twingate-connector:{}".format(instance.name)
        obj = super().__new__(cls, marker)
        obj._instance = instance
        obj._control_plane = vpn_control_plane
        obj._run_id = run_id
        obj._aspects = aspects
        obj._tokens = None
        obj._lock = threading.Lock()
        return obj

    def __repr__(self) -> str:
        """
            :returns: A description without secrets.
        """
        rtnval = "TwingateConnectorKey(instance={!r}, resolved={})".format(
            self._instance.name, self._tokens is not None)
        return rtnval

    def __copy__(self) -> "TwingateConnectorKey":
        """
            A key stands for one connector of one run; copies are the same
            key (like ``copy`` of a ``str``), so a copied spec or result never
            creates a second connector or regenerates tokens.

            :returns: ``self``.
        """
        return self

    def __deepcopy__(self, memo: Dict[int, Any]) -> "TwingateConnectorKey":
        """
            See :meth:`__copy__`.

            :returns: ``self``.
        """
        memo[id(self)] = self
        return self

    def __reduce__(self) -> Any:
        """
            Pickle as the plain marker string: neither the control plane (it
            holds the API key) nor resolved tokens are ever serialised.  An
            unpickled value is not a key; rendering it fails with a clear
            error instead of creating anything.

            :returns: The reduce tuple for ``str(marker)``.
        """
        rtnval = (str, (str.__str__(self),))
        return rtnval

    @property
    def connector_name(self) -> str:
        """
            :returns: The connector name for this instance and run.
        """
        rtnval = render_connector_name(instance=self._instance,
                                       run_id=self._run_id)
        return rtnval

    def resolve_twingate_connector(self) -> TwingateConnectorTokens:
        """
            Make sure the connector exists and return its settings; repeated
            calls return the same tokens.

            :returns: The connector settings.

            :raises: whatever the control plane raises (after removing what
                     this call created); ConfigurationError for an ambiguous
                     connector name.
        """
        with self._lock:
            if self._tokens is None:
                self._tokens = provision_twingate_connector(
                    instance=self._instance,
                    vpn_control_plane=self._control_plane,
                    run_id=self._run_id, aspects=self._aspects)
            rtnval = self._tokens
        return rtnval


def provision_twingate_connector(*, instance: Any, vpn_control_plane: Any,
                                 run_id: str, aspects: Any) -> TwingateConnectorTokens:
    """
        Ensure the Remote Network, create (or adopt) the instance's connector
        and generate its tokens.

        On a failure the objects this call created are removed again (the
        connector, and the Remote Network when this call created it and no
        other connector of the run uses it) before the error propagates.

        :param instance: The joining CloudInstance.
        :param vpn_control_plane: The Twingate control plane.
        :param run_id: The provisioning run id.
        :param aspects: The aspects the venue received.

        :returns: The connector settings.
    """
    call_kwargs = control_plane_call_kwargs(aspects=aspects)
    ledger = twingate_ledger(vpn_control_plane=vpn_control_plane,
                             run_id=run_id, create=True)
    network_slug = vpn_control_plane.network_slug
    remote_network_name = str(instance.vpn_join.network)
    connector_name = render_connector_name(instance=instance, run_id=run_id)

    with ledger.lock:
        # One connector per instance: its tokens cannot be shared, and
        # generating them again for a second host would cut off the first.
        owner = ledger.connectors.get(connector_name, None)
        if owner is not None and owner.instance_name != instance.name:
            err_msg_lines = ["Two instances of this run render the same Twingate "
                             "connector name; refusing to generate its tokens "
                             "again (that would invalidate the first host's)."]
            err_msg_lines.append("CONNECTOR: {}".format(connector_name))
            err_msg_lines.append("INSTANCES: {}, {}".format(owner.instance_name,
                                                            instance.name))
            err_msg_lines.append("Use {name} in vpn_join.hostname_template.")
            err_msg = os.linesep.join(err_msg_lines)
            raise ConfigurationError(err_msg)

        created_network_now = False
        rn_record = ledger.remote_networks.get(remote_network_name, None)
        if rn_record is None:
            remote_network = vpn_control_plane.remote_networks.get_by_name(
                name=remote_network_name, **call_kwargs)
            if remote_network is None:
                remote_network = vpn_control_plane.remote_networks.create(
                    name=remote_network_name, **call_kwargs)
                created_network_now = True
                logger.info("Created Twingate Remote Network %r (id=%s) for "
                            "run %s.", remote_network_name,
                            remote_network.remote_network_id, run_id)
            rn_record = TwingateRemoteNetworkRecord(
                remote_network_id=remote_network.remote_network_id,
                name=remote_network_name, created_by_run=created_network_now)
            ledger.remote_networks[remote_network_name] = rn_record

        created_connector_id: Optional[str] = None
        try:
            connector_id = _find_connector_id(
                vpn_control_plane=vpn_control_plane,
                remote_network_id=rn_record.remote_network_id,
                connector_name=connector_name, call_kwargs=call_kwargs)
            if connector_id is None:
                connector = vpn_control_plane.connectors.create(
                    remote_network_id=rn_record.remote_network_id,
                    name=connector_name, **call_kwargs)
                connector_id = connector.connector_id
                created_connector_id = connector_id
                logger.info("Created Twingate connector %r (id=%s) in Remote "
                            "Network %r for instance %s.", connector_name,
                            connector_id, remote_network_name, instance.name)
            else:
                logger.info("Reusing this run's Twingate connector %r (id=%s) "
                            "for instance %s.", connector_name, connector_id,
                            instance.name)

            # Recorded before the tokens exist so a failure from here on can
            # still be cleaned up by destroy.
            ledger.connectors[connector_name] = TwingateConnectorRecord(
                instance_name=instance.name, connector_name=connector_name,
                connector_id=connector_id,
                remote_network_id=rn_record.remote_network_id,
                remote_network_name=remote_network_name)

            tokens = vpn_control_plane.connectors.generate_tokens(
                connector_id=connector_id, **call_kwargs)
            access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
            refresh_token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
            if not access_token or not refresh_token:
                err_msg_lines = ["Twingate returned no connector token pair."]
                err_msg_lines.append("CONNECTOR: {} (id={})".format(
                    connector_name, connector_id))
                err_msg = os.linesep.join(err_msg_lines)
                raise RuntimeError(err_msg)
        # Remove what this call created, then let the original error
        # propagate unchanged.  ConfigurationError / SemanticError derive from
        # BaseException and pass through untouched (destroy cleans up).
        except Exception:
            _undo_partial_join(vpn_control_plane=vpn_control_plane,
                               ledger=ledger, connector_name=connector_name,
                               created_connector_id=created_connector_id,
                               rn_record=rn_record,
                               created_network_now=created_network_now,
                               call_kwargs=call_kwargs)
            raise

    rtnval = TwingateConnectorTokens(network=network_slug,
                                     access_token=access_token,
                                     refresh_token=refresh_token)
    return rtnval


def _find_connector_id(*, vpn_control_plane: Any, remote_network_id: str,
                       connector_name: str,
                       call_kwargs: Dict[str, Any]) -> Optional[str]:
    """
        Find this run's connector by name inside a Remote Network.

        :returns: The connector id, or None.

        :raises: ConfigurationError when several connectors carry the name.
    """
    matches: List[str] = []
    for connector in vpn_control_plane.remote_networks.iter_connectors(
            remote_network_id=remote_network_id, **call_kwargs):
        if connector.name == connector_name:
            matches.append(connector.connector_id)

    if len(matches) > 1:
        err_msg_lines = ["Several Twingate connectors carry this run's connector "
                         "name; refusing to guess which one to use."]
        err_msg_lines.append("NAME: {}".format(connector_name))
        err_msg_lines.append("IDS: {}".format(", ".join(matches)))
        err_msg = os.linesep.join(err_msg_lines)
        raise ConfigurationError(err_msg)

    rtnval: Optional[str] = matches[0] if len(matches) == 1 else None
    return rtnval


def _undo_partial_join(*, vpn_control_plane: Any, ledger: TwingateJoinLedger,
                       connector_name: str, created_connector_id: Optional[str],
                       rn_record: TwingateRemoteNetworkRecord,
                       created_network_now: bool,
                       call_kwargs: Dict[str, Any]) -> None:
    """
        Best-effort removal of what one failed join created.  A cleanup
        failure is logged and the ledger keeps the record, so destroy retries
        it.
    """
    if created_connector_id is not None:
        try:
            vpn_control_plane.connectors.delete(connector_id=created_connector_id,
                                                **call_kwargs)
            ledger.connectors.pop(connector_name, None)
        # Best effort: the original error is what the caller needs; the
        # record stays in the ledger for destroy.  ConfigurationError /
        # SemanticError (BaseException) are never caught.
        except Exception as cleanup_error:
            logger.warning("Could not remove Twingate connector %r (id=%s) "
                           "after a failed join: %s", connector_name,
                           created_connector_id, cleanup_error)

    if created_network_now is not True:
        return
    still_used = any(record.remote_network_id == rn_record.remote_network_id
                     for record in ledger.connectors.values())
    if still_used:
        return
    try:
        # Only an empty network is removed, as at destroy: another client may
        # have added a connector or a resource since this call created it.
        remaining = list(vpn_control_plane.remote_networks.iter_connectors(
            remote_network_id=rn_record.remote_network_id, **call_kwargs))
        has_resources = vpn_control_plane.remote_networks.has_resources(
            remote_network_id=rn_record.remote_network_id, **call_kwargs)
        if len(remaining) > 0 or has_resources is True:
            logger.warning("Keeping Twingate Remote Network %r (id=%s) after a "
                           "failed join: it is not empty.", rn_record.name,
                           rn_record.remote_network_id)
            return
        vpn_control_plane.remote_networks.delete(
            remote_network_id=rn_record.remote_network_id, **call_kwargs)
        ledger.remote_networks.pop(rn_record.name, None)
    # Best effort, as above.
    except Exception as cleanup_error:
        logger.warning("Could not remove Twingate Remote Network %r (id=%s) "
                       "after a failed join: %s", rn_record.name,
                       rn_record.remote_network_id, cleanup_error)
    return


# ----------------------------------------------------------------------
# Destroy
# ----------------------------------------------------------------------


def destroy_twingate_joins(*, vpn_control_plane: Any, instances: Iterable[Any],
                           run_id: str, aspects: Any, sweep: Any) -> List[str]:
    """
        Delete a run's Twingate connectors, and the Remote Networks the run
        created once they are empty, in DestroySweep style: every step is
        attempted, a missing object counts as deleted, and failures are
        recorded on ``sweep`` for the caller to raise together.

        Connectors are found by the names recomputed from the spec and the run
        id (durable across processes) and by the ids this process recorded
        at apply.  A Remote Network is deleted only when this process
        recorded creating it and it holds no connector and no resource.

        :param vpn_control_plane: The Twingate control plane.
        :param instances: The venue spec's CloudInstances.
        :param run_id: The provisioning run id.
        :param aspects: The aspects the venue received.
        :param sweep: A :class:`DestroySweep` (anything with ``run``).

        :returns: The ids of the connectors deleted.
    """
    deleted: List[str] = []
    call_kwargs = control_plane_call_kwargs(aspects=aspects)
    ledger = twingate_ledger(vpn_control_plane=vpn_control_plane, run_id=run_id)

    # Remote Network name -> wanted connector names.
    wanted: Dict[str, set] = {}
    for instance in instances or []:
        if not is_twingate_join(instance=instance):
            continue
        network = getattr(instance.vpn_join, "network", None)
        if network is None or len(str(network)) == 0:
            continue
        wanted.setdefault(str(network), set()).add(
            render_connector_name(instance=instance, run_id=run_id))

    recorded: List[TwingateConnectorRecord] = []
    if ledger is not None:
        with ledger.lock:
            recorded = list(ledger.connectors.values())
            for name in ledger.remote_networks.keys():
                wanted.setdefault(name, set())
    for record in recorded:
        wanted.setdefault(record.remote_network_name, set()).add(
            record.connector_name)

    for network_name in sorted(wanted.keys()):
        names = wanted[network_name]
        rn_record = None
        if ledger is not None:
            rn_record = ledger.remote_networks.get(network_name, None)

        remote_network_id: Optional[str] = None
        if rn_record is not None and len(rn_record.remote_network_id) > 0:
            remote_network_id = rn_record.remote_network_id
        else:
            found = sweep.run(
                step="twingate remote network {} lookup".format(network_name),
                func=lambda network_name=network_name:
                    vpn_control_plane.remote_networks.get_by_name(
                        name=network_name, **call_kwargs))
            if found is not None:
                remote_network_id = found.remote_network_id

        targets: Dict[str, str] = {}
        for record in recorded:
            if record.remote_network_name == network_name:
                targets[record.connector_id] = record.connector_name
        if remote_network_id is not None:
            live = sweep.run(
                step="twingate connectors in {}".format(network_name),
                func=lambda rn_id=remote_network_id: list(
                    vpn_control_plane.remote_networks.iter_connectors(
                        remote_network_id=rn_id, **call_kwargs)))
            for connector in live or []:
                if connector.name in names:
                    targets[connector.connector_id] = connector.name

        for connector_id in sorted(targets.keys()):
            connector_name = targets[connector_id]
            ok = sweep.attempt(
                step="twingate connector {}".format(connector_name),
                func=lambda connector_id=connector_id:
                    vpn_control_plane.connectors.delete(
                        connector_id=connector_id, **call_kwargs))
            if ok is True:
                deleted.append(connector_id)
                if ledger is not None:
                    with ledger.lock:
                        current = ledger.connectors.get(connector_name, None)
                        if current is not None and current.connector_id == connector_id:
                            ledger.connectors.pop(connector_name, None)

        if (rn_record is not None and rn_record.created_by_run is True
                and len(rn_record.remote_network_id) > 0):
            _delete_remote_network_if_empty(
                vpn_control_plane=vpn_control_plane, ledger=ledger,
                rn_record=rn_record, sweep=sweep, call_kwargs=call_kwargs)

    # Report what is left (a delete that failed, e.g. after the rate-limit
    # retries ran out); the records stay so the next destroy retries them.
    if ledger is not None:
        with ledger.lock:
            left = ["{} (id={})".format(record.connector_name, record.connector_id)
                    for record in ledger.connectors.values()]
            left += ["Remote Network {} (id={})".format(record.name,
                                                        record.remote_network_id)
                     for record in ledger.remote_networks.values()
                     if record.created_by_run is True]
        if len(left) > 0:
            logger.warning("Twingate cleanup of run %s left behind: %s.",
                           run_id, "; ".join(left))

    rtnval = deleted
    return rtnval


def _delete_remote_network_if_empty(*, vpn_control_plane: Any,
                                    ledger: TwingateJoinLedger,
                                    rn_record: TwingateRemoteNetworkRecord,
                                    sweep: Any,
                                    call_kwargs: Dict[str, Any]) -> None:
    """
        Delete a Remote Network this run created once it holds no connector
        and no resource; otherwise leave it and log why.
    """
    step = "twingate remote network {}".format(rn_record.name)
    remaining = sweep.run(
        step="{} connectors".format(step),
        func=lambda: list(vpn_control_plane.remote_networks.iter_connectors(
            remote_network_id=rn_record.remote_network_id, **call_kwargs)))
    if remaining is None:
        return
    has_resources = sweep.run(
        step="{} resources".format(step),
        func=lambda: vpn_control_plane.remote_networks.has_resources(
            remote_network_id=rn_record.remote_network_id, **call_kwargs))
    if has_resources is None:
        return
    if len(remaining) > 0 or has_resources is True:
        logger.warning("Leaving Twingate Remote Network %r (id=%s), created by "
                       "run %s: it still holds %d connector(s)%s.",
                       rn_record.name, rn_record.remote_network_id,
                       ledger.run_id, len(remaining),
                       " and resources" if has_resources is True else "")
        return
    ok = sweep.attempt(
        step=step,
        func=lambda: vpn_control_plane.remote_networks.delete(
            remote_network_id=rn_record.remote_network_id, **call_kwargs))
    if ok is True:
        with ledger.lock:
            ledger.remote_networks.pop(rn_record.name, None)
    return


def delete_twingate_connectors_by_name(*, vpn_control_plane: Any,
                                       names: Iterable[str],
                                       aspects: Any) -> List[str]:
    """
        Best-effort deletion of the connectors carrying the given names, for
        the venues' hostname-based VPN cleanup
        (:func:`ccai.provisioning.venues.vpncleanup.deregister_devices_by_hostname`).
        Failures are logged; SemanticError / ConfigurationError are never
        caught.

        :param vpn_control_plane: The Twingate control plane.
        :param names: The connector names (this run's join hostnames).
        :param aspects: The aspects the venue received.

        :returns: The ids of the connectors deleted.
    """
    deleted: List[str] = []
    wanted = set(names or [])
    if len(wanted) == 0:
        return deleted
    call_kwargs = control_plane_call_kwargs(aspects=aspects)

    connectors_group = getattr(vpn_control_plane, "connectors", None)
    iterate = getattr(connectors_group, "iter", None)
    if iterate is None or not callable(iterate):
        return deleted

    try:
        connectors = list(iterate(**call_kwargs))
    # Best effort like the Tailscale device cleanup: a listing failure is
    # logged and means "nothing found here"; ConfigurationError /
    # SemanticError (BaseException) are never caught.
    except Exception as list_error:
        logger.warning("Best-effort Twingate connector cleanup could not list "
                       "connectors: %s", list_error)
        return deleted

    for connector in connectors:
        if getattr(connector, "name", None) not in wanted:
            continue
        connector_id = getattr(connector, "connector_id", None)
        if connector_id is None or len(str(connector_id)) == 0:
            continue
        try:
            connectors_group.delete(connector_id=connector_id, **call_kwargs)
            deleted.append(connector_id)
        # Best effort, as above.
        except Exception as delete_error:
            logger.warning("Best-effort Twingate connector cleanup failed for "
                           "connector %r (id=%s): %s", connector.name,
                           connector_id, delete_error)

    rtnval = deleted
    return rtnval


def twingate_join_error_text(*, problems: List[str]) -> str:
    """
        One message for a list of join problems.

        :param problems: From :func:`twingate_join_problems`.

        :returns: The message.
    """
    rtnval = "A Twingate vpn_join cannot be provisioned: {}".format(
        " ".join(problems))
    return rtnval


def require_valid_twingate_join(*, instance: Any) -> None:
    """
        Raise when an instance's Twingate join cannot be provisioned.

        :param instance: A CloudInstance with a Twingate ``vpn_join``.

        :raises: ConfigurationError naming every offending field.
    """
    problems = twingate_join_problems(instance=instance)
    if len(problems) > 0:
        err_msg_lines = [twingate_join_error_text(problems=problems)]
        err_msg_lines.append("INSTANCE: {}".format(
            getattr(instance, "name", "<unnamed>")))
        err_msg = os.linesep.join(err_msg_lines)
        raise ConfigurationError(err_msg)
    return


__all__ = [
    "CONTROL_PLANE_RESOURCE_KINDS",
    "REQUIRED_TWINGATE_CLIENT",
    "TWINGATE_CONNECTOR_KIND",
    "TWINGATE_REMOTE_NETWORK_KIND",
    "TwingateConnectorKey",
    "TwingateConnectorRecord",
    "TwingateConnectorTokens",
    "TwingateJoinLedger",
    "TwingateRemoteNetworkRecord",
    "control_plane_call_kwargs",
    "delete_twingate_connectors_by_name",
    "destroy_twingate_joins",
    "is_twingate_control_plane",
    "is_twingate_join",
    "provision_twingate_connector",
    "render_connector_name",
    "require_twingate_control_plane",
    "require_valid_twingate_join",
    "twingate_control_plane_problems",
    "twingate_join_error_text",
    "twingate_join_problems",
    "twingate_join_resources",
    "twingate_ledger",
    "twingate_run_problems",
    "sample_connector_name",
    "restore_twingate_ledger",
    "reconcile_twingate_joins",
    "wanted_connector_names",
]
