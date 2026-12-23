# guest_inspect

Opt-in migration precheck. Exports a VM's disks with nbdkit, runs
[`virt-inspector`](https://libguestfs.org/virt-inspector.1.html) or
[`virt-v2v-inspector`](https://libguestfs.org/virt-v2v-inspector.1.html) across
all of them, and answers three questions:

- **What are the risks on this guest?** Findings with a severity, a stable code,
  what was observed and what to do about it.
- **Roughly how long will this VM take?** A duration range, with the assumptions
  behind it spelled out.
- **Which settings do I need to set myself?** Split explicitly from the ones the
  migration already sets for you.

**This is not part of the migration path.** Migration wall-clock is what matters
there, and an inspection pass buys the migration itself nothing. You run this
deliberately, read the report, and then migrate.

## It takes a VMware snapshot

VDDK cannot read the disks of a powered-on VM without one — every branch of
`buildNbdkitArgs` passes `snapshot=...`. So this is **not** a zero-impact read:
creating and removing a snapshot costs IO on the source VM, and removal can
briefly stun it.

The snapshot is always removed, including on the error paths. If removal ever
fails, the module reports `facts.snapshot_removed: false` and the role prints a
warning — clear that one by hand before migrating, or the migration will stack
another snapshot on top of it.

## How it is put together

| Piece | Does what |
|---|---|
| `guest_inspect` Go module | One vCenter session: gathers facts, snapshots, exports every disk with nbdkit, runs the inspector, tears it all down. Returns raw XML plus facts. |
| `virt_inspector_report` filter | Turns that XML into findings, estimate and suggested settings. Pure function, and it accepts either dialect. |
| this role | Wires the two together, writes artifacts, renders the summary, publishes to AAP. |

## Choosing the inspector

`guest_inspect_inspector` selects which tool runs over the exports. Both read
the same nbdkit NBD URIs, so switching costs nothing but the packages.

| | `virt-inspector` (default) | `virt-v2v-inspector` |
|---|---|---|
| Package | `guestfs-tools` | `virt-v2v` **>= 2.11.6** and `nbdkit-nbd-plugin` |
| Operating systems reported | all of them | one (`--root`, see `guest_inspect_v2v_root`) |
| Installed package list | yes | **no** |
| cloud-init / qemu-guest-agent / VMware-tools rules | run | skipped, and the report says so |
| Per-disk allocated size | no | **yes**, measured over NBD `base:allocation` |

The allocated size is the reason to reach for `virt-v2v-inspector`. It is the
number of bytes `nbdcopy` will actually move, measured over the same export the
copy will read. The default basis is the VMware Tools in-use figure, which is a
floor: it misses swap and unmounted filesystems, and blocks that were freed but
never trimmed are still non-zero and still get copied. When allocated sizes are
present the filter prefers them and labels the estimate `nbd_allocation`.

What you give up is the package list, which `virt-v2v-inspector` has no
equivalent for. Those rules are then reported as skipped rather than as passing
— a missing `cloud-init` finding means "not checked", not "installed".

```yaml
# Better duration estimate, fewer guest rules
guest_inspect_inspector: virt-v2v-inspector
```

### virt-v2v must be 2.11.6 or newer

This is a hard floor, and most conversion hosts do not meet it today. The disks
only ever exist as nbdkit NBD exports, and `-i disk` only learned to read an
NBD URI in virt-v2v 2.11.6 — first stable release 2.12.0. Older builds run
`access()` on the URI, decide it is a missing filename, and fail with:

```
virt-v2v-inspector: error: access: No such file or directory: nbd+unix:///?socket=...
```

RHEL 9.4 ships virt-v2v 2.4.0, which is far below this. Both `nbd+unix://` and
`nbd://` are rejected there — it is not a matter of picking a different URI
form. The role checks the version before the module touches the source VM and
fails with an explanation rather than letting that error surface mid-run.

Versions old enough to lack NBD input also predate the January 2026 change that
added `<root>`, `<mountpoints>` and `<filesystems>` to the output, so they would
feed the rules a guest with no filesystems at all and raise a spurious
`DISK_COUNT_MISMATCH`. The version gate closes off both problems at once.

`virt-v2v-inspector` defaults `--root` to `ask`, which would prompt on a
multi-boot guest and then block until `guest_inspect_timeout` expires, since a
module has no terminal. The role passes `first` instead, and the report carries
a `SINGLE_ROOT_ASSUMED` note so that assumption is visible.

Two things that look like design choices and are actually constraints:

**One module, not "start nbdkit" then "inspect".** nbdkit is started with
`--exit-with-parent`, so it dies the moment the module that started it returns.
A module that only started it would leave nothing listening for the next task.
Owning the whole lifetime in one process also means the snapshot and the nbdkit
children come down on every path out, rather than leaking on every play that
fails halfway.

**The module returns XML, not findings.** The rules live in the filter plugin so
they can be unit-tested against recorded XML with no vCenter, no nbdkit and no
conversion host — `tests/test_guest_inspect_filter.py` runs in well under a
second. The rules are the part that keeps changing as you meet new guests.

The module is a standalone binary rather than a `module_dispatcher` symlink
because it uses `module_utils/nbdkit`, which reaches `module_utils/vmware`,
which links libnbd through cgo. The dispatcher binary must stay free of that.

## Firmware: vSphere wins, always

The kit already derives `hw_firmware_type` and `hw_machine_type` from the vSphere
`config.firmware` property (`migrate.go`) and sets them on the Cinder volume via
`SetImageMetadata`. That source is authoritative — it is how the VM is actually
configured to boot, where an ESP partition on disk is only an inference.

This role **never overrides it**. The guest evidence is used purely as a
cross-check: a disagreement raises `FIRMWARE_DISAGREEMENT`, which usually means a
VM that was converted, re-imaged, or left with a stale configuration.

## The duration estimate

Driven by **in-use bytes, not provisioned size**. `nbdcopy` runs with
`--destination-is-zero`, so what actually gets copied is non-zero data. On the
lab reference VM that was 5.4 GiB of a 20 GiB disk — estimating from the
provisioned size would have been nearly 4x too pessimistic.

The in-use figure comes from the guest filesystems via VMware Tools, so it needs
a powered-on guest with Tools running. When it is unavailable the estimate falls
back to provisioned size and **says so in its assumptions** rather than quietly
producing a confident wrong number.

It is a floor either way, and the report says so when it uses it:

- it excludes swap and anything not mounted;
- blocks freed but never trimmed are still non-zero, and still get copied.

Throughput defaults come from `PROXY_VM_MIGRATION_PATH.md` section 16 and describe
one lab on one network. Override per site with `guest_inspect_throughput_mib_s`.

## Usage

Loop it over `vms_list`, the way `gather_guest_metadata.yml` does. Everything
else comes from variables the collection already defines, or from the module's
own vCenter session — there is no separate list of disks or NBD URIs to maintain.

```yaml
- name: Inspect each VM in vms_list
  ansible.builtin.include_role:
    name: os_migrate.vmware_migration_kit.guest_inspect
  loop: "{{ vms_list }}"
  loop_control:
    loop_var: vm_name
```

Or just run the playbook:

```bash
ansible-playbook -i inventory.yml \
  os_migrate.vmware_migration_kit.guest_inspect \
  -e @secrets.yml -e @vars.yaml
```

Reused as-is: `vcenter_hostname`, `vcenter_username`, `vcenter_password`,
`vmware_insecure`, `libdir`, `transport`, `custom_nbdkit_plugin`,
`nbdkit_options`, `skip_conversion`, `debug`, `os_migrate_vmw_data_dir`.

### Finding the VM

The role does not need to be told where the VM is. If `export_metadata` has
already run, it takes the inventory path from the `hw_folder` in that VM's
`guest_info.json` — the same source `import_workloads` uses for `vddkpath`.
Otherwise the module searches the whole inventory by name, at any folder depth
in any datacenter.

There is deliberately no default path. `/ha-datacenter/vm` is the
standalone-ESXi layout; a vCenter uses `/<datacenter>/vm/<folders...>`, so a
default would be wrong on exactly the setups people use. If two VMs share a
name the module says so and lists both, rather than picking one — set
`guest_inspect_vddk_path` to disambiguate.

## Outputs

| Where | Contents | Survives AAP? |
|---|---|---|
| Job stdout | Per-VM summary, then the wave table | yes |
| `set_stats` → Artifacts tab | `guest_inspect_<vm>` per VM, `guest_inspect_wave` for the run | yes |
| `<data_dir>/<vm>/<inspector>.xml` | Raw inspector output, named after the tool: `virt-inspector.xml` or `virt-v2v-inspector.xml` | **no, see below** |
| `<data_dir>/<vm>/guest_inspect.json` | The full report, including parsed guest detail | **no, see below** |

### The wave table

After the per-VM output, one table covers the whole run — a 50-VM wave is
otherwise a couple of thousand lines nobody reads:

```
 VM                      OS              DISKS   IN USE   ESTIMATE   B  W  I
 -------------------------------------------------------------------------------------
 rhel-9.4-1              rhel 9.4          1/1     5.2G      9 min   0  1  3
 rhel-9.5-2-2disks       rhel 9.5          1/2    47.5G     18 min   1  2  2
──────────────────────────────────────────────────────────────────────────────────────
 Estimated 28 min in total, if the VMs are migrated one after another.
 1 VM with blocking risks:
   rhel-9.5-2-2disks — DISK_COUNT_MISMATCH
```

It comes from `tasks_from: wave_summary`, which the playbook includes after the
loop. Including the role directly in your own play? Call it the same way once
the loop is done.

### Files do not survive AAP

In AAP/AWX the play runs inside an ephemeral execution environment container.
`delegate_to: localhost` writes land **inside that container** and are destroyed
with it, so the XML and JSON are not retrievable after the job unless
`os_migrate_vmw_data_dir` is backed by something persistent:

- expose a host path — Settings → Job Settings → *Paths to expose to isolated
  jobs* (`AWX_ISOLATION_SHOW_PATHS`); or
- add a `volumeMount` for it to your container group's pod spec.

Otherwise rely on stdout and the Artifacts tab, which both survive.

### Artifacts and gating

`set_stats` publishes `guest_inspect_<vm_name>` per VM plus `guest_inspect_wave`
for the run, which puts them in the **Artifacts** panel and hands them to
downstream workflow nodes. The parsed guest detail (every package — 447 of them
on the lab RHEL 9.4 guest, 34 KB against 2.7 KB for the rest) is left out by
default; set `guest_inspect_set_stats_include_guests: true` if you want it.

`guest_inspect_fail_on_blocker` is off by default. Turn it on to gate an AAP
workflow: via the playbook it fails **once at the end of the wave**, listing
every affected VM, rather than aborting on the first one and hiding the state of
the rest.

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
               "volume_image_properties_set_by_kit": {"hw_firmware_type": "uefi", "...": "..."},
               "suggested_volume_image_properties": {"os_distro": "rhel", "...": "..."}},
  "summary":  {"blocker": 0, "warning": 1, "info": 3, "total": 4},
  "ok":       true
}
```
