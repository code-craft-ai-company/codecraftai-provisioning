"""
    .. module:: test_mythos_partA_render
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Regression tests for the Mythos part-A cloud-init fixes
        (MYT-396, MYT-588, MYT-768, MYT-076 renderer side).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from ccai import testbase


from ccai.interfaces.schemasemanticerror import SchemaSemanticError
from ccai.interfaces.vpnjoinspec import VPNJoinSpec
from ccai.provisioning.cloudinit.cloudinitrenderererror import (
    CloudInitRendererError
)
from ccai.provisioning.cloudinit.twingateconnectorsettings import (
    TwingateConnectorSettings
)
from ccai.provisioning.cloudinit.vpncloudinitrenderer import (
    render_azure_cse, render_cloud_init
)
from ccai.provisioning.model.vpn.hostnametemplate import (
    render_instance_hostname
)


def _join(provider: str, template: str = "h1") -> VPNJoinSpec:
    rtnval = VPNJoinSpec(provider=provider, control_plane_credential="cred",
                         hostname_template=template,
                         advertise_tags=["tag:ci"],
                         connector_only=(provider == "twingate"))
    return rtnval


def test_windows_cse_rejects_twingate() -> None:
    """
        MYT-396: a Twingate token is never fed to ``tailscale up``.
    """
    with testbase.raises(CloudInitRendererError):
        render_azure_cse(spec=_join("twingate"), authkey="TG-TOKEN",
                         rendered_hostname="h1",
                         image_family="windows-server")
    return


def test_linux_cse_keeps_argv_quoting() -> None:
    """
        MYT-396: the Linux CSE command is not re-split by ``sh -c``.
    """
    cse = render_azure_cse(spec=_join("tailscale"), authkey="tskey-auth-x",
                           rendered_hostname="h1", image_family="ubuntu")
    command = cse["protectedSettings"]["commandToExecute"]
    assert "sh -c curl -fsSL" not in command
    return


def test_twingate_connector_conf_has_the_documented_settings() -> None:
    """
        MYT-588: connector.conf holds KEY=value lines; tokens never appear
        in the settings repr.
    """
    settings = TwingateConnectorSettings(network="acme",
                                         access_token="AT-1",
                                         refresh_token="RT-1")
    doc = render_cloud_init(spec=_join("twingate"), authkey=None,
                            rendered_hostname="h1", image_family="ubuntu",
                            twingate_connector=settings)
    conf = [entry for entry in doc["write_files"]
            if entry["path"] == "/etc/twingate/connector.conf"][0]
    assert conf["content"] == ("TWINGATE_NETWORK=acme\n"
                               "TWINGATE_ACCESS_TOKEN=AT-1\n"
                               "TWINGATE_REFRESH_TOKEN=RT-1\n")
    assert "AT-1" not in repr(settings)
    return


def test_twingate_without_connector_settings_is_rejected() -> None:
    """
        MYT-588 / D42: connector tokens are never minted.
    """
    with testbase.raises(CloudInitRendererError):
        render_cloud_init(spec=_join("twingate"), authkey="TOKEN",
                          rendered_hostname="h1", image_family="ubuntu")
    return


def test_tailscale_without_authkey_is_rejected() -> None:
    """
        MYT-076: no join is rendered without a minted key.
    """
    with testbase.raises(CloudInitRendererError):
        render_cloud_init(spec=_join("tailscale"), authkey=None,
                          rendered_hostname="h1", image_family="ubuntu")
    return


class _Instance:
    """
        Minimal instance carrying a vpn_join.
    """

    def __init__(self, template: str) -> None:
        self.name = "web"
        self.vpn_join = _join("tailscale", template=template)
        return


def test_hostname_template_tokens() -> None:
    """
        MYT-768: the documented tokens render; an unknown one raises.
    """
    rendered = render_instance_hostname(
        instance=_Instance("{name}-{index}-{run_id}"), index=2, run_id="r1")
    assert rendered == "web-2-r1"
    with testbase.raises(SchemaSemanticError):
        render_instance_hostname(instance=_Instance("{venue}-{name}"))
    return
