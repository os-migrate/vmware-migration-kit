# Copyright (c) 2026 OpenStack tenant migration tools (os-migrate)
# Apache-2.0
"""Turn inspector XML into an advisory migration report.

Two dialects are accepted, and the one in play is detected from the root
element rather than declared by the caller, so a report can be rebuilt from a
saved file:

  <operatingsystems>   virt-inspector, from guestfs-tools. Every OS found, and
                       the installed package list.
  <v2v-inspection>     virt-v2v-inspector. One OS and no package list, but it
                       adds per-disk virtual and allocated sizes and its own
                       firmware verdict.

The difference that matters for the report is the allocated size. virt-v2v
measures it over NBD base:allocation, so it is the number of bytes nbdcopy
will actually move. The VMware Tools in-use figure is a floor derived from
mounted filesystems. When both are available the measured one wins.

The difference that matters for the rules is the package list. Without it the
cloud-init, qemu-guest-agent and VMware-tools rules cannot run, and the report
says so rather than reporting their absence as a clean result.

This is a precheck, and prechecks are opt-in. Nothing here runs on the normal
migration path: migration wall-clock is the thing being optimised, so an
operator asks for this report explicitly, reads it, and then migrates. It
answers three questions and nothing else.

  findings   - what are the risks on this guest, and what do I do about them?
  estimate   - roughly how long will this VM take, and what drives that?
  derived    - which settings does the kit set for me, and which do I have to
               set myself afterwards?

That last split matters and is easy to get wrong. The kit already derives the
firmware pair (hw_firmware_type, hw_machine_type) from the vSphere
config.firmware property, in migrate.go, and sets it on the Cinder volume via
SetImageMetadata. That source is authoritative: it is how the VM is actually
configured to boot, where an ESP partition is only an inference. So this filter
never overrides it. It reports its own firmware evidence purely to flag
disagreement, which means a VM worth looking at by hand.

Everything under suggested_volume_image_properties is the opposite case: facts
that live inside the guest and that vSphere cannot see. They are suggestions
for the operator, not something applied automatically.

Note on trust: virt-inspector reports strings read out of the guest filesystem
(product_name, hostname, package names). They are attacker-controlled if the
guest is. Nothing here is passed to a shell, and sizes are capped, but callers
should not interpolate these values into commands either.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import xml.etree.ElementTree as ET

DOCUMENTATION = r"""
name: virt_inspector_report
short_description: Turn inspector XML into an advisory migration precheck report
version_added: "2.4.0"
description:
  - Parses the XML emitted by C(virt-inspector) or by C(virt-v2v-inspector) and applies
    migration rules to it. The dialect is detected from the root element, so the caller
    does not have to say which tool produced it.
  - Returns C(findings) (risks and what to do about them), C(estimate) (rough migration
    duration and what drives it), C(derived) (settings the kit applies versus settings the
    operator should apply) and a C(summary) count.
  - Advisory only. Nothing here is applied automatically, and it is not meant to run on the
    normal migration path.
  - The filter is pure, so the rules are unit-testable against recorded XML without a lab.
options:
  _input:
    description: The XML document produced by C(virt-inspector) or C(virt-v2v-inspector), as text.
    type: str
    required: true
  expected_disk_count:
    description:
      - Number of disks the VM has according to vCenter. When given and more disks exist
        than virt-inspector saw, a C(DISK_COUNT_MISMATCH) blocker is raised.
    type: int
  conversion_host_distro:
    description:
      - Distro ID of the conversion host, used by the BTRFS rule (RHEL and CentOS kernels
        cannot mount BTRFS, Fedora can).
    type: str
  support_matrix:
    description: Override the built-in distro support matrix.
    type: dict
  vsphere_firmware:
    description:
      - The vSphere C(config.firmware) value for this VM, C(bios) or C(efi).
      - This is the authoritative source and is never overridden. It is compared against the
        firmware evidence found inside the guest, and a disagreement raises
        C(FIRMWARE_DISAGREEMENT).
    type: str
  provisioned_bytes:
    description: Total provisioned size of the VM's disks, for the duration estimate.
    type: int
  used_bytes:
    description:
      - Bytes actually in use across the VM's disks. Strongly preferred over
        O(provisioned_bytes) for the estimate - with C(--destination-is-zero) the copy is
        driven by non-zero data, and on the lab reference VM only 5.4 GiB of a 20 GiB disk
        was non-zero.
      - Ignored when the XML is C(virt-v2v-inspector) output carrying allocated sizes,
        which are measured over NBD and so are the better figure.
    type: int
  used_bytes_source:
    description:
      - Where O(used_bytes) came from, so the estimate can state its own caveats.
      - C(guest_filesystems) means the figure is a floor - it excludes swap and unmounted
        filesystems, and freed-but-untrimmed blocks are still copied.
      - C(nbd_allocation) is set by the filter itself when the figure came from
        C(virt-v2v-inspector) allocated sizes.
    type: str
    choices: [guest_filesystems, nbd_allocation]
  transport:
    description: Which transport the migration will use, for the duration estimate.
    type: str
    choices: [vddk, proxy, nfc]
  runs_v2v:
    description: Whether virt-v2v-in-place will run, which adds a large fixed cost.
    type: bool
    default: true
  throughput_mib_s:
    description: Override the built-in per-transport throughput figures.
    type: dict
author:
  - OpenStack tenant migration tools (@os-migrate)
"""

EXAMPLES = r"""
- name: Build the precheck report
  ansible.builtin.set_fact:
    report: >-
      {{ virt_inspector_stdout
         | os_migrate.vmware_migration_kit.virt_inspector_report(
             expected_disk_count=2, conversion_host_distro='centos') }}
"""

RETURN = r"""
_value:
  description: The precheck report.
  type: dict
"""

# A virt-inspector document with a full package list is a few MB. Anything far
# past that is not something we should be feeding to an XML parser.
MAX_XML_BYTES = 64 * 1024 * 1024

BLOCKER = "blocker"
WARNING = "warning"
INFO = "info"
SEVERITY_ORDER = {BLOCKER: 0, WARNING: 1, INFO: 2}

# The two XML dialects, named after the tool that writes them.
VIRT_INSPECTOR = "virt-inspector"
V2V_INSPECTION = "virt-v2v-inspector"

# Only virt-inspector reports installed packages. virt-v2v-inspector has no
# equivalent at all, which is a different thing from --no-applications having
# suppressed them, and the report distinguishes the two.
DIALECTS_WITH_APPLICATIONS = (VIRT_INSPECTOR,)

# Lowest distro major version whose stock kernel and initramfs already carry
# virtio. Below this the guest boots to a dracut shell on KVM unless the
# initramfs is rebuilt.
VIRTIO_MIN_MAJOR = {
    "rhel": 7,
    "centos": 7,
    "fedora": 20,
    "ubuntu": 12,
    "debian": 7,
    "sles": 11,
    "opensuse": 12,
}

# Mirrors the support table in README.md. Outside this range is a warning, not
# a blocker: it may well work, it just is not something the kit is tested on.
DEFAULT_SUPPORT_MATRIX = {
    "rhel": {"min_major": 8},
    "centos": {"min_major": 8},
    "fedora": {"min_major": 38},
    "ubuntu": {"min_major": 22},
    "debian": {"min_major": 11},
    "windows": {"min_major": 10},
}

# Filesystems that need a conversion host whose kernel can actually mount them.
FS_NEEDING_HOST_SUPPORT = {"btrfs": ("fedora",)}

# Throughput per transport, in MiB/s of data actually copied, measured on the
# lab in PROXY_VM_MIGRATION_PATH.md section 16 with --destination-is-zero in
# place. These are one setup on one network: treat the estimate as an order of
# magnitude, which is why it is reported as a range.
THROUGHPUT_MIB_S = {
    "vddk": 85,     # nbdkit VDDK + nbdcopy, untuned, through NAT
    "proxy": 105,   # hot-add to a proxy VM, 5.4 GiB of non-zero data in 52 s
    "nfc": 260,     # go-nfc plugin
}
DEFAULT_TRANSPORT = "vddk"

# virt-v2v-in-place on the RHEL 9.4 reference guest took 372 s and 380 s on two
# runs. It is a fixed cost: it barely moves with disk size.
V2V_SECONDS = 380

# Snapshot create and remove, volume create, attach and detach, teardown.
FIXED_OVERHEAD_SECONDS = 120

# The spread quoted around the point estimate. Wide on purpose.
ESTIMATE_LOW_FACTOR = 0.6
ESTIMATE_HIGH_FACTOR = 2.0

MIB = 1024 * 1024


def _text(element, tag, default=None):
    """Return the stripped text of a child tag, or default."""
    child = element.find(tag)
    if child is None or child.text is None:
        return default
    value = child.text.strip()
    return value or default


def _int(element, tag, default=None):
    raw = _text(element, tag)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _attr_int(element, name, default=None):
    try:
        return int(element.get(name))
    except (TypeError, ValueError):
        return default


def _finding(severity, code, message, remediation=None, evidence=None):
    return {
        "severity": severity,
        "code": code,
        "message": message,
        "remediation": remediation,
        "evidence": evidence or {},
    }


def _base_device(dev):
    """Map a filesystem device to the physical disk it lives on.

    /dev/sda4 -> sda. LVM and multipath names carry no disk identity, so they
    return None and the caller treats the disk count as unknown rather than
    guessing.
    """
    if not dev or not dev.startswith("/dev/"):
        return None
    name = dev[len("/dev/"):]
    if name.startswith(("mapper/", "dm-", "md")):
        return None
    # sda4 -> sda, vdb1 -> vdb, nvme0n1p2 -> nvme0n1
    if name.startswith("nvme"):
        return name.split("p")[0] if "p" in name else name
    return name.rstrip("0123456789") or None


def _parse_document(xml_text):
    """Validate the input and return (root element, dialect).

    The dialect is taken from the root tag. virt-v2v-inspector emits
    <v2v-inspection>, virt-inspector emits <operatingsystems>. Anything else is
    treated as virt-inspector, because the only thing the dialect selects is
    whether to look for the extra v2v elements, and looking for them in a
    document that has none is harmless.
    """
    if xml_text is None:
        raise ValueError("virt_inspector_report: input is None")
    if isinstance(xml_text, bytes):
        xml_text = xml_text.decode("utf-8", errors="replace")
    if len(xml_text) > MAX_XML_BYTES:
        raise ValueError(
            "virt_inspector_report: input is %d bytes, over the %d byte cap"
            % (len(xml_text), MAX_XML_BYTES)
        )

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError("virt_inspector_report: input is not valid XML: %s" % exc)

    dialect = V2V_INSPECTION if root.tag == "v2v-inspection" else VIRT_INSPECTOR
    return root, dialect


def _parse_v2v_extras(root):
    """Pull the elements only virt-v2v-inspector emits.

    <disks> carries one <disk index=N> per *exported* disk with its
    virtual-size and, when the NBD server answered base:allocation, an
    <allocated estimated='true'>. <firmware type='...'/> sits outside
    <operatingsystem> because firmware is not a property of the OS.
    """
    disks = []
    for disk_el in root.iter("disk"):
        allocated_el = disk_el.find("allocated")
        disks.append(
            {
                "index": _attr_int(disk_el, "index"),
                "virtual_size": _int(disk_el, "virtual-size"),
                "allocated": _int(disk_el, "allocated"),
                # virt-v2v marks this estimated because it cannot always know
                # the final size. Carry the flag through rather than present
                # the number as exact.
                "allocated_estimated": (
                    allocated_el is not None
                    and allocated_el.get("estimated") == "true"
                ),
                "boot_order": _int(disk_el, "boot-order"),
            }
        )

    firmware_el = root.find("firmware")
    firmware = None
    if firmware_el is not None:
        firmware = (firmware_el.get("type") or "").strip().lower() or None

    return {
        "disks": disks,
        "firmware": firmware,
        "program": _text(root, "program"),
        "package": _text(root, "package"),
        "version": _text(root, "version"),
    }


def _parse_guests(root):
    """Parse inspector XML into plain dicts, one per detected OS.

    Both dialects name the fields inside <operatingsystem> identically -
    virt-v2v's generator says so in as many words - so one walk handles both.
    iter() finds the element whether it sits under <operatingsystems> or
    directly under <v2v-inspection>.
    """
    guests = []
    for os_el in root.iter("operatingsystem"):
        mountpoints = {}
        for mp in os_el.iter("mountpoint"):
            if mp.text:
                mountpoints[mp.text.strip()] = mp.get("dev")

        filesystems = {}
        for fs in os_el.iter("filesystem"):
            filesystems[fs.get("dev")] = {
                "type": _text(fs, "type"),
                "label": _text(fs, "label"),
                "uuid": _text(fs, "uuid"),
            }

        # Absent <applications> means virt-inspector ran with --no-applications.
        # That is different from "no packages found", so keep None.
        apps_el = os_el.find("applications")
        applications = None
        if apps_el is not None:
            applications = {}
            for app in apps_el.iter("application"):
                name = _text(app, "name")
                if name:
                    applications[name] = {
                        "version": _text(app, "version"),
                        "release": _text(app, "release"),
                        "arch": _text(app, "arch"),
                    }

        guests.append(
            {
                "root": _text(os_el, "root"),
                "type": _text(os_el, "name"),
                "arch": _text(os_el, "arch"),
                "distro": _text(os_el, "distro"),
                "product_name": _text(os_el, "product_name"),
                "product_variant": _text(os_el, "product_variant"),
                "major_version": _int(os_el, "major_version"),
                "minor_version": _int(os_el, "minor_version"),
                "hostname": _text(os_el, "hostname"),
                "osinfo": _text(os_el, "osinfo"),
                "package_format": _text(os_el, "package_format"),
                "package_management": _text(os_el, "package_management"),
                "format": _text(os_el, "format"),
                "windows_systemroot": _text(os_el, "windows_systemroot"),
                "mountpoints": mountpoints,
                "filesystems": filesystems,
                "applications": applications,
            }
        )
    return guests


def _detect_firmware(guest, v2v_firmware=None):
    """UEFI if there is an ESP, with the bootloader packages as corroboration.

    virt-v2v-inspector works the firmware out itself and reports it in a
    <firmware type='...'/> element. That is a direct reading rather than an
    inference from a mountpoint, so it wins when present - but the ESP and
    package evidence is still collected and returned, because the operator
    reading a FIRMWARE_DISAGREEMENT wants to see what it was based on.
    """
    esp = None
    for mountpoint, dev in guest["mountpoints"].items():
        if mountpoint.rstrip("/").endswith("/boot/efi") or mountpoint == "/boot/efi":
            esp = dev
            break
    apps = guest["applications"] or {}
    efi_packages = sorted(
        name
        for name in apps
        if name.startswith(("grub2-efi", "shim", "grub-efi"))
    )
    evidence = {"esp_device": esp, "efi_packages": efi_packages}
    inferred = "uefi" if (esp or efi_packages) else "bios"

    reported = _normalise_firmware(v2v_firmware)
    if reported is None:
        return inferred, (evidence if inferred == "uefi" else {})

    evidence["inspector_firmware"] = reported
    evidence["inferred_from_disk"] = inferred
    return reported, evidence


def _detected_disks(guest):
    """Disks virt-inspector actually saw, and whether the answer is trustworthy.

    LVM or multipath in the layout means the device names tell us nothing about
    the underlying disk count, so we report unknown instead of a wrong number.
    """
    disks = set()
    opaque = False
    for dev in guest["filesystems"]:
        base = _base_device(dev)
        if base is None:
            opaque = True
        else:
            disks.add(base)
    return sorted(disks), opaque


def _rule_disk_count(guest, expected_disk_count, findings, dialect=VIRT_INSPECTOR):
    disks, opaque = _detected_disks(guest)
    if expected_disk_count is None:
        return disks
    if opaque:
        findings.append(
            _finding(
                INFO,
                "DISK_COUNT_UNKNOWN",
                "Guest uses LVM or multipath, so the disk count cannot be derived "
                "from device names. vCenter reports %d disk(s)." % expected_disk_count,
                remediation="Confirm by hand that every disk is attached to the NBD export.",
                evidence={"expected": expected_disk_count, "filesystems": sorted(guest["filesystems"])},
            )
        )
        return disks
    if len(disks) < expected_disk_count:
        findings.append(
            _finding(
                BLOCKER,
                "DISK_COUNT_MISMATCH",
                "%s saw %d disk(s) (%s) but vCenter reports %d. "
                "The inspection covers only part of the VM."
                % (dialect, len(disks), ", ".join(disks) or "none", expected_disk_count),
                remediation="Export every disk over NBD and pass all of them to %s in "
                "one call." % dialect,
                evidence={"detected": disks, "expected": expected_disk_count},
            )
        )
    return disks


def _rule_filesystems(guest, conversion_host_distro, findings):
    for dev, fs in sorted(guest["filesystems"].items()):
        fstype = (fs.get("type") or "").lower()
        supported_on = FS_NEEDING_HOST_SUPPORT.get(fstype)
        if not supported_on:
            continue
        if conversion_host_distro and conversion_host_distro.lower() in supported_on:
            continue
        findings.append(
            _finding(
                BLOCKER,
                "FS_UNSUPPORTED_ON_CONVERSION_HOST",
                "%s is %s, which the conversion host kernel (%s) cannot mount."
                % (dev, fstype, conversion_host_distro or "unknown"),
                remediation="Use a %s conversion host for this VM."
                % " or ".join(supported_on),
                evidence={"device": dev, "fstype": fstype},
            )
        )


def _rule_packages(guest, findings, dialect=VIRT_INSPECTOR):
    apps = guest["applications"]
    if apps is None:
        # Same missing data, two different causes, two different fixes. Telling
        # a virt-v2v-inspector user to drop --no-applications would send them
        # after a flag that does not exist on that tool.
        if dialect not in DIALECTS_WITH_APPLICATIONS:
            findings.append(
                _finding(
                    INFO,
                    "PACKAGE_RULES_SKIPPED",
                    "%s does not report installed packages, so package-based checks "
                    "(cloud-init, guest agent, VMware tools) did not run." % dialect,
                    remediation="Re-run the precheck with inspector=virt-inspector to "
                    "enable them.",
                    evidence={"inspector": dialect},
                )
            )
        else:
            findings.append(
                _finding(
                    INFO,
                    "PACKAGE_RULES_SKIPPED",
                    "virt-inspector ran without the application list, so package-based "
                    "checks (cloud-init, guest agent, VMware tools) did not run.",
                    remediation="Re-run without --no-applications to enable them.",
                    evidence={"inspector": dialect},
                )
            )
        return

    if "cloud-init" not in apps:
        findings.append(
            _finding(
                WARNING,
                "NO_CLOUD_INIT",
                "cloud-init is not installed, so OpenStack cannot inject SSH keys, "
                "the hostname or network configuration.",
                remediation="Install cloud-init before cutover, or carry the guest's "
                "static network config across and plan console access.",
            )
        )

    if "qemu-guest-agent" not in apps:
        findings.append(
            _finding(
                INFO,
                "NO_QEMU_GA",
                "qemu-guest-agent is not installed. Nova loses graceful shutdown, "
                "filesystem freeze for snapshots and in-guest IP reporting.",
                remediation="Install qemu-guest-agent and set hw_qemu_guest_agent=yes.",
            )
        )

    vmware_tools = sorted(
        name for name in apps if name in ("open-vm-tools", "vmware-tools", "VMware Tools")
    )
    if vmware_tools:
        versions = {name: apps[name].get("version") for name in vmware_tools}
        findings.append(
            _finding(
                WARNING,
                "VMWARE_TOOLS_PRESENT",
                "VMware guest tools are installed (%s). They are useless on "
                "OpenStack and their services will fail on boot."
                % ", ".join("%s %s" % (k, v) for k, v in versions.items()),
                remediation="Remove after cutover, once the guest is confirmed healthy.",
                evidence=versions,
            )
        )


def _rule_virtio(guest, findings):
    distro = (guest.get("distro") or "").lower()
    major = guest.get("major_version")
    if guest.get("type") == "windows":
        findings.append(
            _finding(
                WARNING,
                "WINDOWS_NEEDS_VIRTIO",
                "Windows guests have no in-box virtio drivers and will bluescreen "
                "on KVM unless they are injected before first boot.",
                remediation="Ensure virtio-win >= 1.40 is available to the conversion host.",
            )
        )
        return
    minimum = VIRTIO_MIN_MAJOR.get(distro)
    if minimum is None or major is None:
        return
    if major < minimum:
        findings.append(
            _finding(
                BLOCKER,
                "OLD_KERNEL_NO_VIRTIO",
                "%s %s predates in-box virtio support (needs >= %s). The guest will "
                "drop to a dracut shell on KVM." % (distro, major, minimum),
                remediation="Rebuild the initramfs with virtio drivers before migrating.",
                evidence={"distro": distro, "major_version": major, "minimum": minimum},
            )
        )


def _rule_support_matrix(guest, support_matrix, findings):
    distro = (guest.get("distro") or "").lower()
    major = guest.get("major_version")
    entry = support_matrix.get(distro)
    if entry is None:
        findings.append(
            _finding(
                WARNING,
                "UNSUPPORTED_OS",
                "%s is not in the tested support matrix." % (guest.get("product_name") or distro or "unknown"),
                remediation="Migration may still work, but it is untested. Validate on a clone first.",
                evidence={"distro": distro},
            )
        )
        return
    minimum = entry.get("min_major")
    if minimum is not None and major is not None and major < minimum:
        findings.append(
            _finding(
                WARNING,
                "UNSUPPORTED_OS_VERSION",
                "%s %s is below the tested minimum (%s %s)." % (distro, major, distro, minimum),
                remediation="Migration may still work, but it is untested. Validate on a clone first.",
                evidence={"distro": distro, "major_version": major, "minimum": minimum},
            )
        )


def _normalise_firmware(value):
    """vSphere says 'efi' or 'bios'; we speak 'uefi' or 'bios'."""
    if not value:
        return None
    value = str(value).strip().lower()
    if value in ("efi", "uefi"):
        return "uefi"
    if value == "bios":
        return "bios"
    return value


def _rule_firmware_disagreement(guest_firmware, vsphere_firmware, evidence, findings):
    """vSphere always wins. A mismatch means a VM worth a manual look."""
    if vsphere_firmware is None or guest_firmware == vsphere_firmware:
        return
    findings.append(
        _finding(
            WARNING,
            "FIRMWARE_DISAGREEMENT",
            "vSphere has this VM configured to boot %s, but the disk looks like %s."
            % (vsphere_firmware.upper(), guest_firmware.upper()),
            remediation="The kit follows vSphere, so the volume will be tagged %s. "
            "Check this VM by hand before cutover: it may have been converted, "
            "re-imaged, or have a stale configuration."
            % vsphere_firmware.upper(),
            evidence=dict(evidence, vsphere_firmware=vsphere_firmware,
                          guest_firmware=guest_firmware),
        )
    )


def _derive(guest, guest_firmware, firmware_evidence, vsphere_firmware):
    """Split what the kit already handles from what the operator must do.

    The firmware pair is set automatically by migrate.go from the vSphere
    config.firmware property, so it is reported here as information, not as a
    suggestion. Everything under suggested_volume_image_properties is a fact
    from inside the guest that vSphere cannot see, and that nothing sets today.
    """
    effective_firmware = vsphere_firmware or guest_firmware
    set_by_kit = {}
    if effective_firmware == "uefi":
        # q35 goes with UEFI: the i440fx machine type has no sane OVMF path.
        set_by_kit = {"hw_firmware_type": "uefi", "hw_machine_type": "q35"}

    suggested = {}
    distro = (guest.get("distro") or "").lower()
    if distro:
        suggested["os_distro"] = distro
    major = guest.get("major_version")
    minor = guest.get("minor_version")
    if major is not None:
        suggested["os_version"] = (
            "%s.%s" % (major, minor) if minor is not None else str(major)
        )
    if guest.get("type"):
        suggested["os_type"] = guest["type"]

    # Only safe when the agent is genuinely installed. Tag a volume with this
    # and the agent is absent, and Nova blocks on guest-agent calls until they
    # time out, so it must come from the guest rather than be assumed.
    apps = guest["applications"] or {}
    if "qemu-guest-agent" in apps:
        suggested["hw_qemu_guest_agent"] = "yes"

    disks, opaque = _detected_disks(guest)
    return {
        "firmware": {
            "effective": effective_firmware,
            "vsphere": vsphere_firmware,
            "guest_evidence": guest_firmware,
            "agree": vsphere_firmware is None or vsphere_firmware == guest_firmware,
            "source": "vsphere config.firmware" if vsphere_firmware else "guest disk",
            "detail": firmware_evidence,
        },
        "volume_image_properties_set_by_kit": set_by_kit,
        "suggested_volume_image_properties": suggested,
        "osinfo": guest.get("osinfo"),
        "root_device": guest.get("root"),
        "hostname": guest.get("hostname"),
        "arch": guest.get("arch"),
        "product_name": guest.get("product_name"),
        "disks_detected": disks,
        "disk_count_reliable": not opaque,
        "mountpoints": guest.get("mountpoints"),
    }


def _estimate(provisioned_bytes, used_bytes, transport, runs_v2v, throughput_mib_s,
              used_bytes_source=None):
    """Rough wall-clock for this VM, with the assumptions made explicit.

    The basis matters more than the rate. nbdcopy runs with
    --destination-is-zero, so what gets copied is non-zero data, not provisioned
    size. On the lab reference VM that was 5.4 GiB of a 20 GiB disk: estimating
    from provisioned size would have been nearly 4x too pessimistic.
    """
    # Ansible templating hands back strings, so "{{ ... | sum }}" arrives here
    # as "5798205850" rather than an int. Coerce rather than blow up on it.
    provisioned_bytes = _as_bytes(provisioned_bytes)
    used_bytes = _as_bytes(used_bytes)

    rates = dict(THROUGHPUT_MIB_S)
    if throughput_mib_s:
        rates.update(throughput_mib_s)
    transport = transport or DEFAULT_TRANSPORT
    rate = rates.get(transport, rates[DEFAULT_TRANSPORT])

    assumptions = ["transport %s at ~%d MiB/s" % (transport, rate)]

    if used_bytes:
        copy_bytes = used_bytes
        assumptions.append("copying %.1f GiB of in-use data" % (used_bytes / float(MIB * 1024)))
        if used_bytes_source == "nbd_allocation":
            # Measured, not inferred: virt-v2v walked base:allocation over the
            # same NBD export nbdcopy will read. It is still labelled an
            # estimate by virt-v2v itself, so say so and leave it at that.
            assumptions.append(
                "in-use size was measured over NBD base:allocation by virt-v2v-inspector, "
                "so it covers the whole disk rather than just mounted filesystems - "
                "virt-v2v still labels it an estimate"
            )
        elif used_bytes_source == "guest_filesystems":
            # Two reasons this is a floor rather than an exact figure, both of
            # which push the real copy upwards, and both of which the upper end
            # of the range is there to absorb.
            assumptions.append(
                "in-use size came from the guest filesystems, so it leaves out swap and "
                "anything not mounted, and blocks that were freed but never trimmed are "
                "still non-zero and still get copied - expect the real figure to be higher"
            )
        basis = "used_bytes"
    elif provisioned_bytes:
        copy_bytes = provisioned_bytes
        assumptions.append(
            "copying %.1f GiB, the provisioned size, because in-use size was not supplied - "
            "this is an upper bound and is usually well over the real figure"
            % (provisioned_bytes / float(MIB * 1024))
        )
        basis = "provisioned_bytes"
    else:
        return {
            "available": False,
            "reason": "no disk size supplied, pass provisioned_bytes or used_bytes",
        }

    copy_seconds = (copy_bytes / float(MIB)) / rate
    v2v_seconds = V2V_SECONDS if runs_v2v else 0
    if runs_v2v:
        assumptions.append("virt-v2v-in-place adds ~%d s, near enough fixed" % V2V_SECONDS)
    else:
        assumptions.append("no virt-v2v conversion")
    assumptions.append("~%d s of snapshot, volume and attach overhead" % FIXED_OVERHEAD_SECONDS)

    total = copy_seconds + v2v_seconds + FIXED_OVERHEAD_SECONDS
    return {
        "available": True,
        "basis": basis,
        # The figure the estimate was actually computed from. Reported so a
        # summary can show the same number the estimate used, rather than a
        # different one it happens to have to hand.
        "copy_bytes": int(copy_bytes),
        "copy_bytes_source": used_bytes_source if basis == "used_bytes" else None,
        "transport": transport,
        "throughput_mib_s": rate,
        "copy_seconds": int(copy_seconds),
        "v2v_seconds": v2v_seconds,
        "overhead_seconds": FIXED_OVERHEAD_SECONDS,
        "total_seconds": int(total),
        "low_seconds": int(total * ESTIMATE_LOW_FACTOR),
        "high_seconds": int(total * ESTIMATE_HIGH_FACTOR),
        "human": _human_duration(total),
        "range_human": "%s to %s"
        % (
            _human_duration(total * ESTIMATE_LOW_FACTOR),
            _human_duration(total * ESTIMATE_HIGH_FACTOR),
        ),
        "assumptions": assumptions,
    }


def _as_bytes(value):
    """Coerce a size that may have arrived from Ansible as a string.

    Returns None for anything unusable, including 0 and negatives, so the
    estimate falls through to its next source rather than dividing by a bogus
    figure.
    """
    if value is None or value == "":
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _human_duration(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return "%d s" % seconds
    minutes = seconds // 60
    if minutes < 90:
        return "%d min" % minutes
    return "%d h %02d min" % (minutes // 60, minutes % 60)


def virt_inspector_report(
    xml_text,
    expected_disk_count=None,
    conversion_host_distro=None,
    support_matrix=None,
    vsphere_firmware=None,
    provisioned_bytes=None,
    used_bytes=None,
    used_bytes_source=None,
    transport=None,
    runs_v2v=True,
    throughput_mib_s=None,
):
    """Entry point. See DOCUMENTATION above for the contract."""
    matrix = dict(DEFAULT_SUPPORT_MATRIX)
    if support_matrix:
        matrix.update(support_matrix)
    vsphere_firmware = _normalise_firmware(vsphere_firmware)

    root, dialect = _parse_document(xml_text)
    v2v = _parse_v2v_extras(root) if dialect == V2V_INSPECTION else None

    # Sizes read out of the XML beat the ones the caller passed in, but only
    # where they are genuinely better. allocated is measured over the same NBD
    # export the copy will read; the caller's used_bytes is the VMware Tools
    # floor. virtual-size only fills a gap, since the caller's
    # provisioned_bytes comes from vCenter and is equally authoritative.
    if v2v:
        allocated = [d["allocated"] for d in v2v["disks"] if d["allocated"]]
        if allocated:
            used_bytes = sum(allocated)
            used_bytes_source = "nbd_allocation"
        virtual = [d["virtual_size"] for d in v2v["disks"] if d["virtual_size"]]
        if virtual and not _as_bytes(provisioned_bytes):
            provisioned_bytes = sum(virtual)

    estimate = _estimate(provisioned_bytes, used_bytes, transport, runs_v2v,
                         throughput_mib_s, used_bytes_source)

    guests = _parse_guests(root)
    findings = []

    if not guests:
        findings.append(
            _finding(
                BLOCKER,
                "NO_OS_DETECTED",
                "%s found no operating system on the exported disks." % dialect,
                remediation="Check that the system disk is the one exported over NBD, "
                "and that the guest is powered off so its filesystems are consistent.",
            )
        )
        return {
            "inspector": dialect,
            "disks": v2v["disks"] if v2v else [],
            "guests": [],
            "derived": {},
            "estimate": estimate,
            "findings": findings,
            "summary": _summarise(findings),
            "ok": False,
        }

    if len(guests) > 1:
        findings.append(
            _finding(
                WARNING,
                "MULTIPLE_OS_DETECTED",
                "%d operating systems were found. Only the first is used to derive "
                "migration properties." % len(guests),
                evidence={"roots": [g.get("root") for g in guests]},
            )
        )
    elif dialect == V2V_INSPECTION:
        # virt-v2v-inspector reports exactly one OS by construction, and the
        # module runs it with --root first to keep it non-interactive. A
        # single <operatingsystem> therefore proves nothing about whether the
        # guest multi-boots, where virt-inspector would have listed them all.
        findings.append(
            _finding(
                INFO,
                "SINGLE_ROOT_ASSUMED",
                "%s reports one operating system per run and was given --root first, "
                "so a multi-boot guest would be reported as this OS alone." % dialect,
                remediation="Re-run the precheck with inspector=virt-inspector if this "
                "guest might have more than one OS installed.",
                evidence={"root": guests[0].get("root")},
            )
        )

    primary = guests[0]

    if primary.get("format") == "installer":
        findings.append(
            _finding(
                WARNING,
                "INSTALLER_MEDIA",
                "The disk looks like installer media rather than an installed system.",
            )
        )

    # virt-v2v only started reporting root, mountpoints and filesystems in
    # January 2026. Older output has none of them, which is indistinguishable
    # from a guest whose disks hold no filesystems - and that would raise a
    # DISK_COUNT_MISMATCH blocker and a bogus BIOS verdict on a guest that is
    # perfectly fine. Say what is actually wrong and skip the rules that have
    # nothing to work on.
    #
    # The role cannot reach this: reading an NBD URI needs virt-v2v 2.11.6,
    # which is newer than the change. A saved file handed straight to the
    # filter can.
    truncated = (
        dialect == V2V_INSPECTION
        and not primary["filesystems"]
        and not primary["mountpoints"]
    )
    if truncated:
        findings.append(
            _finding(
                WARNING,
                "INSPECTOR_OUTPUT_TRUNCATED",
                "This %s output carries no filesystems, mountpoints or root device. "
                "virt-v2v only began reporting them in 2026-01; %s is older."
                % (dialect, v2v.get("version") or "the version that produced it"),
                remediation="Upgrade virt-v2v to 2.11.6 or later, which is required to "
                "read NBD exports anyway, or use inspector=virt-inspector. The disk, "
                "OS and firmware rules are skipped until then.",
                evidence={"version": v2v.get("version")},
            )
        )
    else:
        _rule_disk_count(primary, expected_disk_count, findings, dialect)
        _rule_filesystems(primary, conversion_host_distro, findings)
    _rule_packages(primary, findings, dialect)
    _rule_virtio(primary, findings)
    _rule_support_matrix(primary, matrix, findings)

    guest_firmware, firmware_evidence = _detect_firmware(
        primary, v2v["firmware"] if v2v else None
    )
    # On truncated output the guest evidence is the absence of an ESP that was
    # never reported either way, so it is not evidence. Comparing it against
    # vSphere would manufacture a disagreement out of nothing.
    if not truncated:
        _rule_firmware_disagreement(guest_firmware, vsphere_firmware, firmware_evidence,
                                    findings)

    derived = _derive(primary, guest_firmware, firmware_evidence, vsphere_firmware)
    effective = derived["firmware"]["effective"]
    if truncated and vsphere_firmware is None:
        # Nothing to go on: no ESP, no packages, no <firmware> element.
        findings.append(
            _finding(
                INFO,
                "FIRMWARE_UNKNOWN",
                "Firmware could not be determined: this inspector output carries no "
                "firmware element and no mountpoints to infer an ESP from.",
                remediation="Pass vsphere_firmware, which the kit already reads from the "
                "vSphere VM config and is authoritative anyway.",
            )
        )
    else:
        findings.append(
            _finding(
                INFO,
                "UEFI_FIRMWARE" if effective == "uefi" else "BIOS_FIRMWARE",
                "Guest boots with %s, according to %s."
                % (effective.upper(), derived["firmware"]["source"]),
                remediation=(
                    "The kit sets hw_firmware_type=uefi and hw_machine_type=q35 on the "
                    "volume for you. No action needed."
                    if effective == "uefi"
                    else None
                ),
                evidence=firmware_evidence,
            )
        )

    if derived["suggested_volume_image_properties"]:
        findings.append(
            _finding(
                INFO,
                "SUGGESTED_VOLUME_PROPERTIES",
                "The kit does not set these, and they come from inside the guest where "
                "vSphere cannot see them: %s."
                % ", ".join(
                    "%s=%s" % kv
                    for kv in sorted(derived["suggested_volume_image_properties"].items())
                ),
                remediation="openstack volume set --image-property <k>=<v> <volume>, "
                "after the migration and before first boot.",
                evidence=derived["suggested_volume_image_properties"],
            )
        )

    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["code"]))
    summary = _summarise(findings)
    return {
        # Which tool produced the XML, so a reader of the saved JSON knows why
        # the package rules are present or absent.
        "inspector": dialect,
        # Per-disk virtual and allocated sizes. Empty for virt-inspector,
        # which does not report them.
        "disks": v2v["disks"] if v2v else [],
        "guests": guests,
        "derived": derived,
        "estimate": estimate,
        "findings": findings,
        "summary": summary,
        "ok": summary["blocker"] == 0,
    }


def _summarise(findings):
    counts = {BLOCKER: 0, WARNING: 0, INFO: 0}
    for finding in findings:
        counts[finding["severity"]] += 1
    counts["total"] = len(findings)
    return counts


class FilterModule(object):
    def filters(self):
        return {"virt_inspector_report": virt_inspector_report}
