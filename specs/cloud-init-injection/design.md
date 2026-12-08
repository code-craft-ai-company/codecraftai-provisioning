# Design

## Overview

The cloud-init-injection module is the venue-shared payload renderer.  It exists for
exactly one reason: the same bootstrap behaviour (install Tailscale or Twingate, bring
up the link with a freshly minted auth key, hostname, and tags) is needed on every
venue, and reimplementing it in nine venue plugins would guarantee drift.  The plan's
§8 commitments require the renderer to be one module shared by all.

The renderer accepts a `VPNJoinSpec`, a minted auth-key string, a rendered hostname,
and the target image family.  It produces a venue-agnostic cloud-init document
fragment that the venue plugin merges with whatever else it wants to ship in
`user_data`.  Two thin wrappers adapt the same fragment into Azure CSE and vSphere
guest-customization shapes.

Secret quoting is the load-bearing safety property here.  The cloud-init log file is
world-readable on more than one venue; even with ephemeral auth keys the rendered
payload must not let a tag value or hostname injection escape into the shell.

---

## Architecture

```
   VPNJoinSpec  +  authkey  +  rendered_hostname  +  image_family
                            │
                            ▼
              render_cloud_init(...) ──► Dict (cloud-init YAML fragment)
                            │
            ┌───────────────┴────────────────┐
            ▼                                ▼
   render_azure_cse(...)         render_vsphere_guest_customization(...)
   (PowerShell on Windows,        (userData for Linux,
    bash on Linux)                 sysprep RunOnceCommands on Windows)
            │                                │
            ▼                                ▼
   Azure CustomScript Extension   vSphere VmGuestCustomizationSpec
```

---

## Cloud-Init Fragment Shape

```yaml
# Result of render_cloud_init for tailscale + ubuntu
write_files:
  - path: /etc/tailscale/authkey
    owner: root:root
    permissions: '0400'
    content: |
      tskey-auth-xxxxxxxxxxxxx

  - path: /etc/tailscale/bringup.sh
    owner: root:root
    permissions: '0700'
    content: |
      #!/bin/bash
      set -euo pipefail
      AUTHKEY="$(cat /etc/tailscale/authkey)"
      HOST="web-01"
      TAGS="tag:lab,tag:web"
      tailscale up \
        --auth-key="${AUTHKEY}" \
        --hostname="${HOST}" \
        --advertise-tags="${TAGS}"

runcmd:
  - [ sh, -c, "curl -fsSL https://tailscale.com/install.sh | sh" ]
  - [ /etc/tailscale/bringup.sh ]
```

The auth key never appears as a YAML scalar that the shell sees directly; it lives in
a root-only file that the bring-up script reads.  Hostname and tags are interpolated
into the script's shell context via assigned variables and quoted at the
`tailscale up` invocation.

---

## Data Model

```python
def render_cloud_init(*, spec: VPNJoinSpec,
                      authkey: str,
                      rendered_hostname: str,
                      image_family: str) -> Dict[str, Any]: ...


def render_azure_cse(*, spec: VPNJoinSpec,
                     authkey: str,
                     rendered_hostname: str,
                     image_family: str) -> Dict[str, Any]: ...


def render_vsphere_guest_customization(*, spec: VPNJoinSpec,
                                       authkey: str,
                                       rendered_hostname: str,
                                       image_family: str) -> Dict[str, Any]: ...


class CloudInitRendererError(Exception):
    """Raised when an unsupported image family is requested."""


# Derived from the model's ImageFamily enum; families are resolved with
# normalize_family so aliases ("amazonlinux", "rockylinux", "windows") work.
SUPPORTED_WINDOWS_FAMILIES = {"windows-server"}
SUPPORTED_LINUX_FAMILIES = {"ubuntu", "debian", "rhel", "rocky", "almalinux",
                            "fedora", "amazon-linux"}

def is_windows_family(*, image_family: str) -> bool: ...
```

---

## Twingate Branch

For `spec.provider == "twingate"` (D80) the venue's `mint_vpn_authkey` returns a
`TwingateConnectorKey` (`model/vpn/twingatejoin.py`), not an auth key. Minting
calls nothing remote. When the renderer renders the bootstrap of an instance
it is about to create, it resolves the key:

1. Look up the Remote Network named by `vpn_join.network` (`remoteNetwork(name:)`).
   Create it if it is missing, and record it as created by this run.
2. Find the run's connector by name in that Remote Network, or create it with
   `connectorCreate`. The name is `vpn_join.hostname_template` rendered with
   `{name}`, `{instance_name}` and `{run_id}`. Both `{run_id}` and a
   per-instance token (`{name}` or `{instance_name}`) are required; `{index}`
   and unknown tokens are refused. Validation also refuses two instances that
   would render the same name, because connector tokens cannot be shared and
   generating them again invalidates the first host's pair. At apply, a
   connector this run minted for one instance is never re-tokened for another.
3. Call `connectorGenerateTokens` once. A failure after step 1 or 2 removes what
   this call created before the error propagates.

The renderer then writes:

- `/etc/twingate/connector.conf` (0400, root): `TWINGATE_NETWORK=<network slug>`,
  `TWINGATE_ACCESS_TOKEN`, `TWINGATE_REFRESH_TOKEN`. These are the three keys
  documented at https://www.twingate.com/docs/connectors-on-linux. Values are
  limited to a token/URL character set.
- `/etc/twingate/bringup.sh` (0700). It moves `connector.conf` aside, reads the
  three keys into the environment (it never `source`s the file and never puts a
  value on a command line), and runs Twingate's
  `https://binaries.twingate.com/connector/setup.sh`. That script installs
  `twingate-connector` from packages.twingate.com, writes `connector.conf` 0600
  and runs `systemctl enable --now twingate-connector`. bringup.sh then deletes
  the staged copy. It has no `set -x` and echoes no value.
- One `runcmd` entry: `["/etc/twingate/bringup.sh"]`. No token is in `runcmd`.

Tokens get the same treatment as the Tailscale auth key. They are never logged
(`TwingateConnectorKey` / `TwingateConnectorTokens` / `TwingateConnectorSettings`
reprs are redacted), and persisted state redacts `connector.conf` write_files.
NoCloud cidata staging (0700 dir, 0600 files) and the destroy-time ISO
deletion apply because the tokens travel in user-data. A re-apply that finds the
instance renders nothing, so it neither creates a second connector nor
regenerates (and so invalidates) the tokens of a running one.

`advertise_routes` / `advertise_tags` are refused for Twingate. Routes are
Twingate Resources, which this join does not manage. Windows images are refused,
because the connector is Linux only.

Images: Twingate's setup script installs with `apt-get` or `dnf` and exits
"not supported" otherwise. Validation therefore accepts Ubuntu, Debian, Fedora,
RHEL / Rocky / AlmaLinux 8 or newer, and Amazon Linux 2023 or newer. It refuses
RHEL 7 and Amazon Linux 2, which have only yum. The check uses the declared
`image.family` / `image.version`. A custom image that declares a family it
does not match cannot be detected; there the setup script fails at boot and
the connector stays offline.

Every venue that renders cloud-init runs these checks in `validate()` via
`vpn_join_errors`, so nothing is created in Twingate for a spec that cannot
work. RunPod and CoreWeave refuse Twingate joins outright.

The API key behind the control plane must have the **Read, Write & Provision**
level, which `connectorGenerateTokens` requires
(https://www.twingate.com/docs/api-overview). A weaker key fails with an error
naming that level. The Admin API allows 20 writes per minute; each joined
instance costs two writes (create, generate tokens). The client re-sends 429
answers within its retry budget (restclient-twingate `AspectsTwingate`), so
large runs slow down instead of failing.

The Twingate connector does not give the host an overlay IP, so the renderer
emits no hostname registration step (per §3 plan asymmetry).

### Destroy

`CloudProvisioner.destroy` runs the venue's `_destroy_impl` and then deletes the
run's connectors through `destroy_twingate_joins`, attempting every step. The
connector cleanup runs even when the venue teardown raises. A
`ProvisioningDestroyError` is merged with the cleanup failures; any other error
propagates unchanged after the cleanup (ConfigurationError / SemanticError are
never caught). Connectors are found by the names recomputed from the spec and
run id, and by the recorded ids. A connector that is already gone counts as
deleted. A Remote Network is deleted only when the run's record says the run
created it and it holds no connector and no resource. Whatever could not be
deleted, for example after the rate-limit retries ran out, is logged as "left
behind" and raised as `ProvisioningDestroyError`; the next destroy retries it.

The engine records the connectors (`vpn_connector`) and run-created Remote
Networks (`vpn_remote_network`, `created_by_run`) in the venue's apply result,
even when apply fails, and VERIFY does not look for them in venue inventory.
With a state store, `ProvisioningEngine.destroy` and a re-apply of the same
run id first rebuild the run's Twingate record from those entries in
`result.yaml`. A destroy in a fresh process therefore also deletes the Remote
Network the run created, and a re-apply keeps the created-by-run flag. After a
re-apply, connectors whose instance left the spec are deleted, and so are
run-created Remote Networks that nothing uses any more, once empty.

A `TwingateConnectorKey` is copied as itself (copies never create a second
connector) and pickles to its plain marker string: neither the control plane
(which holds the API key) nor resolved tokens are serialised.

The control plane is the venue's `vpn_control_plane`. For a Twingate join it must
be a `ccai.restclient.twingate.TwingateClient` from
`codecraftai-restclient-twingate>=1.4.0` (checked at mint; this package does not
declare the dependency). RunPod and CoreWeave refuse Twingate joins, because
neither has cloud-init.

---

## Module Layout

```
source/packages/ccai/provisioning/cloudinit/
├── vpncloudinitrenderer.py        # render_cloud_init, render_azure_cse,
│                                  # render_vsphere_guest_customization
├── pythonenvcloudinitrenderer.py  # render_python_env_cloud_init (python-env-bootstrap)
├── cloudinitmerge.py              # merge_cloud_init_fragments
├── bootstraprenderer.py           # render_instance_cloud_init / render_instance_user_data
└── secretquoting.py               # shared quoting helpers
```

The VPN renderer was the only fragment producer when this spec was written;
`bootstraprenderer` now composes it with the Python-environment fragment (see
[python-env-bootstrap](../python-env-bootstrap/design.md)).  Every Linux venue path now
calls the composer (`render_instance_user_data` / `render_instance_cloud_init`)
or merges `render_python_env_cloud_init` where it owns a venue-specific payload
shape (vsphere guest customisation, Hyper-V NoCloud ISO); `render_cloud_init`
is only called directly by the composer and by the Windows wrappers.

---

## See Also

- [vpn-join-spec](../vpn-join-spec/design.md) — defines `VPNJoinSpec` and the
  renderer contract.
- [python-env-bootstrap](../python-env-bootstrap/design.md) — the Python
  virtual-environment fragment merged alongside this one.
- [provisioning-engine-pipeline](../provisioning-engine-pipeline/design.md) —
  invokes the renderer during `BOOTSTRAP_VPN`.
- `codecraftai-credentials/specs/tailscale-credentials` — auth-key source.
- `codecraftai-credentials/specs/twingate-credentials` — connector token source.
- `codecraftai-interop-vsphere/specs/vsphere-guest-customization` — consumer of the
  vSphere wrapper.
- venue plugins (aws, azure, gcp, ...): each call the renderer at instance-create
  time.

---

## Testing Strategy

- **Unit tests** — render a known `VPNJoinSpec` for each supported image family;
  snapshot-assert the output YAML structure.
- **Tag-injection test** — render with a tag containing whitespace and shell
  metacharacters; assert the rendered shell parses safely.
- **Auth-key quoting test** — render with an auth key containing `$`, backticks,
  and quotes; assert the key reaches the daemon intact (simulated by parsing the
  rendered shell with `shlex`).
- **Image-family rejection test** — an unknown family propagates the model's
  `SchemaSemanticError` unchanged (never downgraded to `CloudInitRendererError`;
  semantic errors must stop the run).
- **Property tests (`hypothesis`) ⊙:**
  - `cloud_init_yaml_validity_property` — for any spec, `yaml.safe_load(render)`
    succeeds.
  - `secret_appears_once_property` — auth key appears exactly once in the rendered
    document and only inside the `write_files.content` for the authkey file.
  - `tag_roundtrip_property` — tag values survive render→`yaml.safe_load`→assert
    equality.
  - `azure_cse_json_validity_property` — for any spec, `json.dumps(render_azure_cse)`
    succeeds and round-trips through `json.loads`.
