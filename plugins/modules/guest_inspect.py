#!/usr/bin/python

DOCUMENTATION = r"""
module: guest_inspect
short_description: Inspect a VMware guest's filesystems with virt-inspector over nbdkit.
description:
  - Exports every disk of a VM with nbdkit and runs C(virt-inspector) against all of them at
    once, returning the raw XML together with the vSphere facts that only a vCenter session
    can supply.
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
  no_applications:
    description:
      - Skip the guest package list. Considerably faster on a guest with many packages, at
        the cost of the rules that depend on it (cloud-init, qemu-guest-agent, VMware tools).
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
  - guestfs-tools (virt-inspector)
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
    - The raw C(virt-inspector) XML, covering every disk of the VM.
    - Feed it to the C(virt_inspector_report) filter rather than parsing it in a playbook.
  returned: on success
  type: str
  sample: "<?xml version=\"1.0\"?>\n<operatingsystems>...</operatingsystems>"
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
