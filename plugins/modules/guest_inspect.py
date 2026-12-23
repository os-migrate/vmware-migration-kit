#!/usr/bin/python

DOCUMENTATION = r"""
module: guest_inspect
short_description: Inspect a VMware guest's filesystems with virt-inspector or virt-v2v-inspector over nbdkit.
description:
  - Exports every disk of a VM with nbdkit and runs an inspector against all of them at
    once, returning the raw XML together with the vSphere facts that only a vCenter session
    can supply.
  - Either C(virt-inspector) or C(virt-v2v-inspector) can do the inspecting, over the same
    exports. See O(inspector) for the trade-off between them.
  - The module returns XML rather than findings. The rules that turn it into risks, an
    estimate and suggested settings live in the
    C(os_migrate.vmware_migration_kit.virt_inspector_report) filter plugin, so they can be
    unit-tested against recorded XML with no lab.
  - It must run on the conversion host, which is where nbdkit, the VDDK libraries and
    C(guestfs-tools) are.
  - Everything is done in one module rather than a start-nbdkit task followed by an inspect
    task, because nbdkit is started with C(--exit-with-parent) and would die as soon as a
    module that only started it returned. Doing it in one process also means the snapshot
    and the nbdkit children are torn down on every path out, including the error ones.
  - B(This takes a VMware snapshot.) VDDK cannot read the disks of a powered-on VM without
    one, so this is not a zero-impact read. Creating and removing a snapshot costs IO on
    the source VM, and removal can briefly stun it. The snapshot is always removed, and a
    line is written to the log before it is taken.
  - Nothing is changed on either side, so the module always reports C(changed=false).
author: "OpenStack tenant migration tools (@os-migrate)"
version_added: "2.4.0"
options:
  server:
    description:
      - vCenter hostname or IP address.
    type: str
    required: true
  user:
    description:
      - vCenter username.
    type: str
    required: true
  password:
    description:
      - vCenter password.
    type: str
    required: true
  vmname:
    description:
      - Name of the VM to inspect.
    type: str
    required: true
  vddkpath:
    description:
      - Inventory folder the VM lives in, for example C(/Datacenter/vm/Production).
      - Optional. When it is empty, or the VM is not found under it, the module searches
        the whole inventory by name instead, at any folder depth in any datacenter.
      - Supply it when several VMs share a name, which the module reports rather than
        guessing at. The rest of the kit takes it from the C(hw_folder) in the
        C(guest_info.json) that C(export_metadata) writes.
      - There is no default. C(/ha-datacenter/vm) is the standalone-ESXi layout, and a
        vCenter uses C(/<datacenter>/vm/<folders...>).
    type: str
  libdir:
    description:
      - Directory holding the VMware VDDK libraries.
    type: str
    default: /usr/lib/vmware-vix-disklib
  vmware_insecure:
    description:
      - Skip TLS certificate verification for vCenter.
    type: bool
    default: false
  compression:
    description:
      - Compression used by the VDDK transport.
    type: str
    default: fastlz
  custom_nbdkit_plugin:
    description:
      - Path to a custom nbdkit plugin, either a C(.so) or an nbdkit Python plugin C(.py)
        such as OpenVixDiskLib. Empty uses the built-in vddk plugin.
    type: str
  nbdkit_options:
    description:
      - Extra C(key=value) parameters appended to the nbdkit command. Only honoured
        together with O(custom_nbdkit_plugin).
    type: dict
  inspector:
    description:
      - Which inspector to run over the nbdkit exports.
      - C(virt-inspector) reports every operating system on the disks plus the installed
        package list, which the cloud-init, qemu-guest-agent and VMware-tools rules need.
      - C(virt-v2v-inspector) reports one operating system and no package list, but adds
        per-disk virtual and allocated sizes. The allocated figure is measured over NBD
        C(base:allocation), so it is the number of bytes C(nbdcopy) will move, and makes a
        far better duration estimate than the VMware Tools in-use figure.
      - C(virt-v2v-inspector) additionally requires C(virt-v2v) B(2.11.6 or newer) and the
        C(nbdkit-nbd-plugin) package, because virt-v2v proxies each NBD URI through the
        latter.
      - The version floor is hard. The disks exist only as nbdkit NBD exports, and reading
        an NBD URI with C(-i disk) arrived in virt-v2v 2.11.6 (2.12.0 stable). Older
        builds, including the 2.4.0 on RHEL 9.4, treat the URI as a filename and fail with
        C(access: No such file or directory). The C(guest_inspect) role checks this before
        calling the module; a standalone caller should check it too.
    type: str
    choices: [virt-inspector, virt-v2v-inspector]
    default: virt-inspector
  v2v_root:
    description:
      - Passed to C(virt-v2v-inspector) as C(--root). Ignored by C(virt-inspector).
      - The tool's own default is C(ask), which prompts on a guest with more than one root
        filesystem. A module has no terminal, so that would block until O(inspect_timeout)
        expired.
      - Accepts C(first), C(single), or a device such as C(/dev/sda2).
    type: str
    default: first
  no_applications:
    description:
      - Skip the guest package list. Considerably faster on a guest with many packages, at
        the cost of the rules that depend on it (cloud-init, qemu-guest-agent, VMware tools).
      - Ignored when O(inspector) is C(virt-v2v-inspector), which never reports an
        application list in the first place.
    type: bool
    default: false
  inspect_timeout:
    description:
      - Seconds allowed for the whole run. Without C(/dev/kvm) the libguestfs appliance
        falls back to TCG emulation and needs considerably longer.
    type: int
    default: 1800
  debug:
    description:
      - Verbose logging to C(/tmp/osm-guest-inspect-<vm>-<id>.log).
    type: bool
    default: false
requirements:
  - nbdkit with the VDDK plugin
  - guestfs-tools (virt-inspector), when O(inspector) is C(virt-inspector)
  - virt-v2v >= 2.11.6 and nbdkit-nbd-plugin, when O(inspector) is C(virt-v2v-inspector)
notes:
  - Runs on the conversion host.
  - Takes and removes a VMware snapshot of the source VM.
"""

EXAMPLES = r"""
- name: Inspect a guest before migrating it
  os_migrate.vmware_migration_kit.guest_inspect:
    server: "{{ vcenter_hostname }}"
    user: "{{ vcenter_username }}"
    password: "{{ vcenter_password }}"
    vmname: "{{ vm_name }}"
    vmware_insecure: true
  register: inspection

- name: Turn the XML into risks, an estimate and suggested settings
  ansible.builtin.set_fact:
    report: >-
      {{ inspection.xml
         | os_migrate.vmware_migration_kit.virt_inspector_report(
             expected_disk_count=inspection.facts.disk_count,
             vsphere_firmware=inspection.facts.firmware,
             used_bytes=inspection.facts.used_bytes,
             provisioned_bytes=inspection.facts.provisioned_bytes) }}
"""

RETURN = r"""
xml:
  description:
    - The raw inspector XML, covering every disk of the VM.
    - C(virt-inspector) returns an C(<operatingsystems>) document and
      C(virt-v2v-inspector) a C(<v2v-inspection>) one. The
      C(virt_inspector_report) filter accepts either and detects which from the root
      element, so feed it to that rather than parsing it in a playbook.
  returned: on success
  type: str
  sample: "<?xml version=\"1.0\"?>\n<operatingsystems>...</operatingsystems>"
inspector:
  description: Which inspector produced O(xml), so the dialect is known without sniffing it.
  returned: on success
  type: str
  sample: virt-inspector
facts:
  description: What vCenter knows about the VM, gathered in the same session.
  returned: always
  type: dict
  contains:
    moid:
      description: Managed object id of the VM.
      type: str
    power_state:
      description: C(poweredOn), C(poweredOff) or C(suspended).
      type: str
    firmware:
      description:
        - The vSphere C(config.firmware) value, C(bios) or C(efi). Authoritative for how
          the VM boots, and what the kit already uses to tag the Cinder volume.
      type: str
    guest_id:
      description: Guest OS id configured on the VM, which may be stale.
      type: str
    guest_full_name:
      description: Guest OS name as reported by VMware Tools, which may be stale.
      type: str
    tools_status:
      description: VMware Tools running status.
      type: str
    disk_count:
      description: Number of virtual disks. Compare against what virt-inspector saw.
      type: int
    disks:
      description: Per-disk key, label, capacity, datastore path and thin provisioning.
      type: list
      elements: dict
    provisioned_bytes:
      description: Sum of the disks' declared capacity.
      type: int
    used_bytes:
      description:
        - Bytes in use across the guest filesystems, via VMware Tools. Zero when Tools is
          not running.
        - A floor rather than an exact figure - it leaves out swap and anything unmounted,
          and blocks freed but never trimmed are still copied.
      type: int
    used_bytes_source:
      description: C(guest_filesystems) when the in-use figure was obtained, empty otherwise.
      type: str
    snapshot_taken:
      description: Whether a snapshot was created.
      type: bool
    snapshot_removed:
      description:
        - Whether it was removed again. False here with C(snapshot_taken) true means a
          snapshot was left behind and needs removing by hand.
      type: bool
  sample:
    moid: vm-145632
    power_state: poweredOn
    firmware: efi
    disk_count: 2
    provisioned_bytes: 21474836480
    used_bytes: 5798205850
    used_bytes_source: guest_filesystems
    snapshot_taken: true
    snapshot_removed: true
"""
