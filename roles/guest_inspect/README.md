# guest_inspect

Opt-in migration precheck. Runs
[`virt-inspector`](https://libguestfs.org/virt-inspector.1.html) against the NBD
export of a VM's disks and answers three questions:

- **What are the risks on this guest?** Findings with a severity, a stable code,
  what was observed and what to do about it.
- **Roughly how long will this VM take?** A duration range, with the assumptions
  behind it spelled out.
- **Which settings do I need to set myself?** Split explicitly from the ones the
  migration already sets for you.

**This is not part of the migration path.** Migration wall-clock is what matters
there, and an inspection pass buys the migration itself nothing. You run this
deliberately, read the report, and then migrate. It changes nothing on either
side.

## Where it runs

On the host that can read the disks — normally the conversion host, with nbdkit
already serving. It needs `guestfs-tools` installed.

Without `/dev/kvm` the libguestfs appliance runs under TCG emulation and the
inspection goes from seconds to minutes. The role warns when it detects this.

## Firmware: vSphere wins, always

The kit already derives `hw_firmware_type` and `hw_machine_type` from the vSphere
`config.firmware` property (`migrate.go`) and sets them on the Cinder volume via
`SetImageMetadata`. That source is authoritative — it is how the VM is actually
configured to boot, where an ESP partition on disk is only an inference.

This role **never overrides it**. Pass `guest_inspect_vsphere_firmware` and the
guest evidence is used purely as a cross-check: a disagreement raises
`FIRMWARE_DISAGREEMENT`, which usually means a VM that was converted, re-imaged,
or left with a stale configuration, and is worth a manual look before cutover.

## The duration estimate

The estimate is driven by **in-use bytes, not provisioned size**. `nbdcopy` runs
with `--destination-is-zero`, so what actually gets copied is non-zero data. On
the lab reference VM that was 5.4 GiB of a 20 GiB disk — estimating from the
provisioned size would have been nearly 4x too pessimistic.

The role collects both figures from vCenter itself (`guest_inspect_gather_size`,
on by default). The in-use figure comes from the guest filesystems via VMware
Tools, so it needs a powered-on guest with Tools running. When that is not
available the estimate falls back to provisioned size and **says so in its
assumptions** rather than quietly producing a confident wrong number.

Two reasons the in-use figure is a floor rather than an exact answer, both
stated in the report when it is used:

- it excludes swap and anything not mounted;
- blocks freed but never trimmed are still non-zero, and still get copied.

Default throughput figures come from `PROXY_VM_MIGRATION_PATH.md` section 16 and
describe one lab on one network. Override them per site with
`guest_inspect_throughput_mib_s`. The output is a range for a reason.

Note that size collection lives here rather than in `export_metadata`: these are
vCenter round-trips that only this report consumes, and the migration path is
kept free of work it has no use for.

## Usage

```yaml
- name: Precheck
  ansible.builtin.include_role:
    name: os_migrate.vmware_migration_kit.guest_inspect
  vars:
    guest_inspect_vm_name: rhel-9.5-2-2disks
    guest_inspect_nbd_uris:
      - "nbd://?socket=/tmp/osm-nbdkit-rhel-9.5-2-2disks-1.sock"
      - "nbd://?socket=/tmp/osm-nbdkit-rhel-9.5-2-2disks-2.sock"
    guest_inspect_expected_disk_count: 2
    guest_inspect_vsphere_firmware: efi
    guest_inspect_used_bytes: 5798205850
    guest_inspect_transport: proxy
```

**List every disk.** Inspecting a subset hides whatever is on the others. Set
`guest_inspect_expected_disk_count` from the disk list `export_metadata` already
collects and a partial export becomes a visible finding rather than a silent gap.

## Outputs

| Path | Contents |
|---|---|
| `<data_dir>/<vm>/virt-inspector.xml` | Raw virt-inspector output |
| `<data_dir>/<vm>/guest_inspect.json` | The full report |

Also published through `set_stats` as `guest_inspect_<vm_name>`, which puts it in
the **Artifacts** panel of the AAP/AWX job and hands it to downstream workflow
nodes. `guest_inspect_fail_on_blocker` is off by default; turn it on to use the
precheck as a gate in a workflow.

## Findings

| Code | Severity | Meaning |
|---|---|---|
| `NO_OS_DETECTED` | blocker | No OS on the exported disks |
| `DISK_COUNT_MISMATCH` | blocker | Fewer disks inspected than vCenter reports |
| `FS_UNSUPPORTED_ON_CONVERSION_HOST` | blocker | BTRFS on a non-Fedora conversion host |
| `OLD_KERNEL_NO_VIRTIO` | blocker | Guest predates in-box virtio; will drop to a dracut shell |
| `FIRMWARE_DISAGREEMENT` | warning | vSphere and the guest disk disagree on firmware |
| `NO_CLOUD_INIT` | warning | No key, hostname or network injection |
| `VMWARE_TOOLS_PRESENT` | warning | open-vm-tools should be removed after cutover |
| `WINDOWS_NEEDS_VIRTIO` | warning | virtio-win must be injected before first boot |
| `UNSUPPORTED_OS`, `UNSUPPORTED_OS_VERSION` | warning | Outside the tested support matrix |
| `MULTIPLE_OS_DETECTED` | warning | Only the first OS drives the report |
| `INSTALLER_MEDIA` | warning | Disk looks like installer media |
| `SUGGESTED_VOLUME_PROPERTIES` | info | Properties the operator may want to set by hand |
| `UEFI_FIRMWARE` / `BIOS_FIRMWARE` | info | What the volume will be tagged with, and why |
| `DISK_COUNT_UNKNOWN` | info | LVM or multipath; disk count cannot be derived |
| `NO_QEMU_GA` | info | No graceful shutdown or filesystem freeze |
| `PACKAGE_RULES_SKIPPED` | info | Ran with `--no-applications`; package rules did not run |

## Report shape

```json
{
  "findings": [ {"severity": "...", "code": "...", "message": "...",
                 "remediation": "...", "evidence": {}} ],
  "estimate": {"available": true, "basis": "used_bytes", "range_human": "5 min to 18 min",
               "total_seconds": 552, "assumptions": ["..."]},
  "derived":  {"firmware": {"effective": "uefi", "vsphere": "uefi",
                            "guest_evidence": "uefi", "agree": true},
               "volume_image_properties_set_by_kit": {"hw_firmware_type": "uefi", ...},
               "suggested_volume_image_properties": {"os_distro": "rhel", ...}},
  "summary":  {"blocker": 0, "warning": 1, "info": 3, "total": 4},
  "ok":       true
}
```

The rules live in `plugins/filter/guest_inspect.py` and are unit-tested against
recorded XML in `tests/test_guest_inspect_filter.py` — no lab required.
