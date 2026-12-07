# Hyper-V Provisioning Venue

`HypervCloudProvisioner` realises the neutral cloud-resource model on
Microsoft Hyper-V hosts.  Hyper-V exposes no REST API in the OS; the venue
drives the `Hyper-V` PowerShell module through the
[`codecraftai-interop-hyperv`](../../../../../../../codecraftai-interop-hyperv)
`HypervClient`, which runs cmdlets over WinRM via an `ICommandRunner`.

## Lifecycle

The venue implements the five-verb `CloudProvisioner` lifecycle —
`validate / plan / apply / destroy / inventory` — described in
[cloud-provisioner-lifecycle](../../../../../../specs/cloud-provisioner-lifecycle/design.md).

* **validate** — shape + semantic checks, no remote I/O.  Rejects
  unsupported kinds (see mapping table).
* **plan** — read-only `Get-VMSwitch` / `Get-VM` / `Get-VHD`; emits
  CREATE / SKIP / UPDATE actions.  VM hardware drift surfaces as UPDATE.
* **apply** — VMSwitch ensure → parent VHD verification → differencing
  boot VHDX → `New-VM` → processor/memory sizing → data VHDX attach →
  network adapter → `Set-VM -Notes` → cloud-init ISO mount → `Start-VM`.
  Idempotent: `apply ∘ apply` makes no further mutating calls.
* **destroy** — `Stop-VM -Force` → `Remove-VM` → boot VHDX and cidata ISO
  deletion → data VHDX deletion → VPN device cleanup → `Remove-VMSwitch`
  for run-owned switches.
* **inventory** — enumerates run-id-owned VMs using KVP-reported IPs.

## Mapping Table

| Neutral model         | Hyper-V primitive                              |
| --------------------- | ---------------------------------------------- |
| `CloudNetwork`        | VMSwitch (External when a host adapter is set, otherwise Internal) |
| `CloudSubnet`         | folded; DHCP/static handled via cloud-init     |
| `CloudSecurityGroup`  | no native surface — warn at validate           |
| `CloudKeyPair`        | seeded into cloud-init `ssh_authorized_keys`   |
| `CloudImage`          | parent VHD/VHDX path resolved by `HvResolver`  |
| `CloudInstance`       | VM (Gen2) via `New-VM` + differencing boot VHDX |
| `CloudStorageVolume`  | additional VHDX + `Add-VMHardDiskDrive`        |
| `CloudInterconnect`   | HPC kinds unsupported — `validate`-error       |
| `CloudObjectBucket`   | unsupported — `validate`-error                 |
| `CloudLoadBalancer`   | unsupported — `validate`-error                 |
| `CloudDnsRecord`      | external — warn at validate                    |
| `CloudSharedFilesystem` | attach-only SMB share (`VENUE_NATIVE`)       |
| `VPNJoinSpec`         | cloud-init in a NoCloud ISO (Linux) or `SetupComplete.cmd` (Windows) |
| Tags + run-id         | JSON envelope under the `ccai` key in `VM.Notes` |

## VPN Join

A VM carrying `vpn_join` has the cloud-init snippet from
[vpn-join-spec](../../../../../../specs/vpn-join-spec/design.md) rendered by
the shared M6 `vpncloudinitrenderer` and folded into the NoCloud
`user-data` (Linux) or a PowerShell unattend script in `SetupComplete.cmd`
(Windows).  Destroy de-registers VPN devices through the injected
`IVPNControlPlane`.

## Host paths

VM and volume names become file and folder names on the host:
`<vhd_root>\<vm>-boot.vhdx`, `<vm_root>\<vm>`, `<vhd_root>\<volume>-data.vhdx`
and `<iso_root>\<vm>-cidata.iso`. Each path is built in one helper in
`hvapplystages.py` (`boot_vhdx_path`, `vm_folder_path`, `data_vhdx_path`,
`cidata_iso_path`), which refuses a name that is not a plain file name part:
a path separator, `:`, a character Windows forbids, a control character,
`.` or `..`, a trailing dot or space, or a reserved device name (`CON`,
`NUL`, `COM1` ...). validate reports such instance and volume names before
apply; destroy, which takes VM names back from the host, records a refused
delete as a sweep failure instead of deleting outside the root directory.

## Bootstrap delivery

For a Linux guest the NoCloud `cidata` ISO is built in-process and written
to `<iso_root>\<name>-cidata.iso` on the host with `host.write_file`, then
attached as a DVD drive. For a Windows guest `SetupComplete.cmd` is written
into the boot VHDX with `vhdx.inject_file` while the VM is still off. Both
need codecraftai-interop-hyperv 1.4.0 or later; validate refuses an older
client for an instance that needs them. If delivery fails, the new VM, its
boot VHDX and its cidata ISO are removed and the delivery error is raised,
so a re-apply creates it again. A cleanup step that fails during this
rollback is logged and does not replace the delivery error.

The cidata ISO holds the cloud-init user-data, which can include the minted
VPN auth key, so the venue deletes it with `host.delete_file`
(codecraftai-interop-hyperv 1.5.0 or later; validate refuses an older
client for an instance that gets an ISO):

* **destroy** deletes `<iso_root>\<name>-cidata.iso` after the VM is
  removed (an attached ISO is in use). It does this for every VM this run
  owns, by the `VM.Notes` run marker. Apply also records the ISOs it wrote
  in the run's ownership record, so a re-run of destroy deletes an ISO
  whose VM an earlier destroy already removed. A recorded name that another
  VM now carries is left alone. A missing file is not an error, so a
  second destroy is safe. A failed delete is reported like any other
  destroy step: the rest of the teardown still runs and destroy raises
  `ProvisioningDestroyError` naming the `cidata iso <name>` step.
* The ISO path is always built by the same helper that writes it, and only
  from a VM name that is a plain file name. A name with a path separator,
  `:` or another character Windows forbids is refused and never turned
  into a path.

### What the host can see during the upload

With interop-hyperv 1.5.0, `host.write_file` and `vhdx.inject_file` send
the ISO / `SetupComplete.cmd` bytes on the runner's standard input when the
runner that provisioning is given declares
`RunnerCapabilities(private_stdin=True)`. Then the content (including the
VPN auth key) is not on any command line. Provisioning does nothing extra
for this: it depends only on the runner passed to the `HypervClient`. With
a runner that does not declare `private_stdin`, interop-hyperv keeps the
1.4.0 path and sends the content as base64 chunks on the PowerShell command
line. With a remote SSH runner a chunk can then briefly appear in the
host's process list, and a runner that logs its argv logs the chunks.

## Live runs

Integration runs are gated by `RUN_LIVE_HYPERV=1` against a homelab
Hyper-V host; the unit suite uses an in-memory `MockHypervClient`.
