"""
    .. module:: _twingatecontrolplanefake
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: An in-memory Twingate tenant and a control-plane fake with the
        ``TwingateClient`` api-group surface provisioning uses (D80).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

    The fake mirrors ``ccai.restclient.twingate.TwingateClient`` 1.4.0:
    ``network_slug``, ``remote_networks.get_by_name / create / delete /
    iter_connectors / has_resources`` and ``connectors.create /
    generate_tokens / delete / iter``.  Deletes of missing objects succeed
    (the client treats a "does not exist" answer as deleted).  Several fakes
    may share one :class:`FakeTwingateTenant` to model a fresh process
    talking to the same Twingate network.
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional


@dataclass
class FakeRemoteNetwork:
    remote_network_id: str
    name: str
    location: str = "OTHER"


@dataclass
class FakeConnector:
    connector_id: str
    name: str
    remote_network_id: str
    state: str = "DEAD_NO_HEARTBEAT"


class FakeTwingateTenant:
    """
        The state of one Twingate network, plus a call log and failure
        injection shared by every fake talking to it.
    """

    def __init__(self) -> None:
        self.networks: Dict[str, FakeRemoteNetwork] = {}
        self.connectors: Dict[str, FakeConnector] = {}
        self.resources: Dict[str, List[str]] = {}
        self.calls: List[Any] = []
        self.failures: Dict[str, List[BaseException]] = {}
        self.hooks: Dict[str, Callable[[], None]] = {}
        self.issued_tokens: List[str] = []
        self._next_id = 0
        return

    def fail(self, *, operation: str, error: BaseException, times: int = 1) -> None:
        """
            Make the next ``times`` calls of ``operation`` raise ``error``.
        """
        self.failures.setdefault(operation, []).extend([error] * times)
        return

    def note(self, operation: str, **kwargs: Any) -> None:
        self.calls.append((operation, dict(kwargs)))
        hook = self.hooks.pop(operation, None)
        if hook is not None:
            hook()
        pending = self.failures.get(operation, [])
        if len(pending) > 0:
            raise pending.pop(0)
        return

    def operations(self) -> List[str]:
        rtnval = [name for name, _ in self.calls]
        return rtnval

    def new_id(self, prefix: str) -> str:
        self._next_id += 1
        rtnval = "{}{}".format(prefix, self._next_id)
        return rtnval

    def add_network(self, *, name: str) -> FakeRemoteNetwork:
        network = FakeRemoteNetwork(remote_network_id=self.new_id("RN"), name=name)
        self.networks[network.remote_network_id] = network
        return network

    def add_connector(self, *, name: str, remote_network_id: str) -> FakeConnector:
        connector = FakeConnector(connector_id=self.new_id("CN"), name=name,
                                  remote_network_id=remote_network_id)
        self.connectors[connector.connector_id] = connector
        return connector


class _FakeRemoteNetworks:

    def __init__(self, tenant: FakeTwingateTenant) -> None:
        self._tenant = tenant
        return

    def get_by_name(self, *, name: str, aspects: Any = None) -> Optional[FakeRemoteNetwork]:
        self._tenant.note("remote_networks.get_by_name", name=name)
        for network in self._tenant.networks.values():
            if network.name == name:
                return network
        return None

    def create(self, *, name: str, location: Optional[str] = None,
               aspects: Any = None) -> FakeRemoteNetwork:
        self._tenant.note("remote_networks.create", name=name, location=location)
        rtnval = self._tenant.add_network(name=name)
        return rtnval

    def delete(self, *, remote_network_id: str, aspects: Any = None) -> None:
        self._tenant.note("remote_networks.delete", remote_network_id=remote_network_id)
        self._tenant.networks.pop(remote_network_id, None)
        return None

    def iter_connectors(self, *, remote_network_id: str,
                        aspects: Any = None) -> Iterator[FakeConnector]:
        self._tenant.note("remote_networks.iter_connectors",
                          remote_network_id=remote_network_id)
        found = [c for c in self._tenant.connectors.values()
                 if c.remote_network_id == remote_network_id]
        for connector in found:
            yield connector
        return

    def has_resources(self, *, remote_network_id: str, aspects: Any = None) -> bool:
        self._tenant.note("remote_networks.has_resources",
                          remote_network_id=remote_network_id)
        rtnval = len(self._tenant.resources.get(remote_network_id, [])) > 0
        return rtnval


class _FakeConnectors:

    def __init__(self, tenant: FakeTwingateTenant) -> None:
        self._tenant = tenant
        return

    def create(self, *, remote_network_id: str, name: Optional[str] = None,
               aspects: Any = None) -> FakeConnector:
        self._tenant.note("connectors.create", remote_network_id=remote_network_id,
                          name=name)
        rtnval = self._tenant.add_connector(name=name or "auto",
                                            remote_network_id=remote_network_id)
        return rtnval

    def generate_tokens(self, *, connector_id: str, aspects: Any = None) -> Dict[str, str]:
        self._tenant.note("connectors.generate_tokens", connector_id=connector_id)
        serial = len(self._tenant.issued_tokens) // 2 + 1
        access = "tgAT.SECRET.{}.{}".format(connector_id, serial)
        refresh = "tgRT.SECRET.{}.{}".format(connector_id, serial)
        self._tenant.issued_tokens.extend([access, refresh])
        rtnval = {"access_token": access, "refresh_token": refresh}
        return rtnval

    def delete(self, *, connector_id: str, aspects: Any = None) -> None:
        self._tenant.note("connectors.delete", connector_id=connector_id)
        self._tenant.connectors.pop(connector_id, None)
        return None

    def iter(self, *, aspects: Any = None) -> Iterator[FakeConnector]:
        self._tenant.note("connectors.iter")
        for connector in list(self._tenant.connectors.values()):
            yield connector
        return


class FakeTwingateControlPlane:
    """
        The ``TwingateClient`` surface provisioning calls, over a tenant.
    """

    def __init__(self, *, tenant: Optional[FakeTwingateTenant] = None,
                 network_slug: str = "acme") -> None:
        self.tenant = tenant if tenant is not None else FakeTwingateTenant()
        self.network_slug = network_slug
        self.remote_networks = _FakeRemoteNetworks(self.tenant)
        self.connectors = _FakeConnectors(self.tenant)
        return

    def mint_authkey(self, **kwargs: Any) -> str:
        raise AssertionError("A Twingate join must never call mint_authkey.")

    def list_devices(self, *, aspects: Any = None) -> List[Any]:
        raise AssertionError("A Twingate join must never list devices.")

    def delete_device(self, *, device_id: str, aspects: Any = None) -> None:
        raise AssertionError("A Twingate join must never delete devices.")
