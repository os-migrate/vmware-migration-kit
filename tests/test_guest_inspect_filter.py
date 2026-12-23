"""Rules tests for the virt_inspector_report filter.

The point of keeping the rules engine pure is that it can be exercised against
recorded XML with no lab, no nbdkit and no vCenter. The main fixture is real
output from a RHEL 9.4 UEFI guest; the rest are hand-built minimal documents.
"""

import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "plugins" / "filter"))

from guest_inspect import virt_inspector_report  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"


def codes(report):
    return {f["code"] for f in report["findings"]}


def by_code(report, code):
    for finding in report["findings"]:
        if finding["code"] == code:
            return finding
    raise AssertionError("no finding %s in %s" % (code, sorted(codes(report))))


@pytest.fixture()
def rhel94():
    return (FIXTURES / "virt_inspector_rhel94_uefi.xml").read_text()


@pytest.fixture()
def v2v_rhel94():
    """virt-v2v-inspector output for the same guest as the rhel94 fixture."""
    return (FIXTURES / "v2v_inspection_rhel94_uefi.xml").read_text()


def minimal_v2v(body="", disks="", firmware=""):
    return (
        "<v2v-inspection>"
        "<program>virt-v2v-inspector</program><package>virt-v2v</package>"
        "<version>2.7.1</version>"
        + disks
        + firmware
        + "<operatingsystem>"
        "<name>linux</name><distro>rhel</distro><arch>x86_64</arch>"
        "<major_version>9</major_version><root>/dev/sda1</root>"
        + body
        + "</operatingsystem></v2v-inspection>"
    )


def minimal(body, apps="<applications/>"):
    return (
        "<operatingsystems><operatingsystem>"
        "<root>/dev/sda1</root><name>linux</name><arch>x86_64</arch>"
        + body
        + apps
        + "</operatingsystem></operatingsystems>"
    )


# --------------------------------------------------------------------------
# The real fixture
# --------------------------------------------------------------------------


def test_rhel94_separates_kit_applied_from_operator_applied(rhel94):
    """The kit sets firmware itself; os_distro and friends are the operator's job."""
    report = virt_inspector_report(rhel94, vsphere_firmware="efi")
    derived = report["derived"]
    assert derived["volume_image_properties_set_by_kit"] == {
        "hw_firmware_type": "uefi",
        "hw_machine_type": "q35",
    }
    suggested = derived["suggested_volume_image_properties"]
    assert suggested["os_distro"] == "rhel"
    assert suggested["os_version"] == "9.4"
    # Firmware must never leak into the operator's list: the kit owns it.
    assert "hw_firmware_type" not in suggested
    assert derived["osinfo"] == "rhel9.4"


def test_rhel94_flags_vmware_tools_and_missing_agent(rhel94):
    report = virt_inspector_report(rhel94)
    assert "VMWARE_TOOLS_PRESENT" in codes(report)
    assert "NO_QEMU_GA" in codes(report)
    # cloud-init is installed on this guest, so no warning for it.
    assert "NO_CLOUD_INIT" not in codes(report)
    assert (
        "hw_qemu_guest_agent"
        not in report["derived"]["suggested_volume_image_properties"]
    )


def test_rhel94_is_supported_and_has_no_blockers(rhel94):
    report = virt_inspector_report(rhel94)
    assert report["summary"]["blocker"] == 0
    assert report["ok"] is True
    assert "UNSUPPORTED_OS" not in codes(report)
    assert "OLD_KERNEL_NO_VIRTIO" not in codes(report)


def test_rhel94_single_disk_against_two_disk_vm_is_a_blocker(rhel94):
    """The bug we actually hit: inspecting one VMDK of a two-disk VM."""
    report = virt_inspector_report(rhel94, expected_disk_count=2)
    finding = by_code(report, "DISK_COUNT_MISMATCH")
    assert finding["severity"] == "blocker"
    assert finding["evidence"] == {"detected": ["sda"], "expected": 2}
    assert report["ok"] is False


def test_rhel94_matching_disk_count_is_clean(rhel94):
    report = virt_inspector_report(rhel94, expected_disk_count=1)
    assert "DISK_COUNT_MISMATCH" not in codes(report)


def test_findings_are_sorted_blockers_first(rhel94):
    report = virt_inspector_report(rhel94, expected_disk_count=2)
    severities = [f["severity"] for f in report["findings"]]
    assert severities[0] == "blocker"
    assert severities == sorted(severities, key=["blocker", "warning", "info"].index)


# --------------------------------------------------------------------------
# Firmware
# --------------------------------------------------------------------------


def test_bios_guest_gets_no_firmware_properties():
    xml = minimal(
        "<distro>centos</distro><major_version>9</major_version>"
        '<mountpoints><mountpoint dev="/dev/sda1">/</mountpoint></mountpoints>'
        '<filesystems><filesystem dev="/dev/sda1"><type>xfs</type></filesystem></filesystems>'
    )
    report = virt_inspector_report(xml)
    assert report["derived"]["firmware"]["effective"] == "bios"
    assert report["derived"]["volume_image_properties_set_by_kit"] == {}
    assert "BIOS_FIRMWARE" in codes(report)


def test_uefi_detected_from_packages_without_mounted_esp():
    xml = minimal(
        "<distro>ubuntu</distro><major_version>24</major_version>",
        apps="<applications><application><name>grub-efi-amd64</name>"
        "<version>2.12</version></application></applications>",
    )
    report = virt_inspector_report(xml)
    assert report["derived"]["firmware"]["effective"] == "uefi"


# --------------------------------------------------------------------------
# Filesystem and layout rules
# --------------------------------------------------------------------------


def test_btrfs_blocks_on_rhel_conversion_host_but_not_fedora():
    xml = minimal(
        "<distro>fedora</distro><major_version>40</major_version>"
        '<filesystems><filesystem dev="/dev/sda2"><type>btrfs</type></filesystem></filesystems>'
    )
    on_centos = virt_inspector_report(xml, conversion_host_distro="centos")
    assert by_code(on_centos, "FS_UNSUPPORTED_ON_CONVERSION_HOST")["severity"] == "blocker"

    on_fedora = virt_inspector_report(xml, conversion_host_distro="fedora")
    assert "FS_UNSUPPORTED_ON_CONVERSION_HOST" not in codes(on_fedora)


def test_lvm_layout_reports_unknown_disk_count_rather_than_guessing():
    xml = minimal(
        "<distro>rhel</distro><major_version>9</major_version>"
        "<filesystems>"
        '<filesystem dev="/dev/mapper/rhel-root"><type>xfs</type></filesystem>'
        '<filesystem dev="/dev/sda1"><type>xfs</type></filesystem>'
        "</filesystems>"
    )
    report = virt_inspector_report(xml, expected_disk_count=3)
    assert "DISK_COUNT_UNKNOWN" in codes(report)
    assert "DISK_COUNT_MISMATCH" not in codes(report)
    assert report["derived"]["disk_count_reliable"] is False


# --------------------------------------------------------------------------
# Package rules
# --------------------------------------------------------------------------


def test_missing_cloud_init_warns():
    xml = minimal("<distro>rhel</distro><major_version>9</major_version>")
    report = virt_inspector_report(xml)
    assert by_code(report, "NO_CLOUD_INIT")["severity"] == "warning"


def test_qemu_guest_agent_sets_image_property():
    xml = minimal(
        "<distro>rhel</distro><major_version>9</major_version>",
        apps="<applications><application><name>qemu-guest-agent</name>"
        "<version>8.2.0</version></application></applications>",
    )
    report = virt_inspector_report(xml)
    assert (
        report["derived"]["suggested_volume_image_properties"]["hw_qemu_guest_agent"]
        == "yes"
    )
    assert "NO_QEMU_GA" not in codes(report)


def test_no_applications_element_disables_package_rules_instead_of_lying():
    """--no-applications must not be read as 'cloud-init is missing'."""
    xml = (
        "<operatingsystems><operatingsystem><root>/dev/sda1</root>"
        "<name>linux</name><distro>rhel</distro><major_version>9</major_version>"
        "</operatingsystem></operatingsystems>"
    )
    report = virt_inspector_report(xml)
    assert "PACKAGE_RULES_SKIPPED" in codes(report)
    assert "NO_CLOUD_INIT" not in codes(report)
    assert "NO_QEMU_GA" not in codes(report)


# --------------------------------------------------------------------------
# Guest OS rules
# --------------------------------------------------------------------------


def test_old_rhel_without_inbox_virtio_blocks():
    xml = minimal("<distro>rhel</distro><major_version>6</major_version>")
    report = virt_inspector_report(xml)
    assert by_code(report, "OLD_KERNEL_NO_VIRTIO")["severity"] == "blocker"


def test_windows_warns_about_virtio_drivers():
    xml = (
        "<operatingsystems><operatingsystem><root>/dev/sda2</root>"
        "<name>windows</name><distro>windows</distro><major_version>10</major_version>"
        "<applications/></operatingsystem></operatingsystems>"
    )
    report = virt_inspector_report(xml)
    assert "WINDOWS_NEEDS_VIRTIO" in codes(report)


def test_unknown_distro_warns_but_does_not_block():
    xml = minimal("<distro>gentoo</distro><major_version>2</major_version>")
    report = virt_inspector_report(xml)
    assert by_code(report, "UNSUPPORTED_OS")["severity"] == "warning"
    assert report["summary"]["blocker"] == 0


def test_support_matrix_can_be_overridden():
    xml = minimal("<distro>gentoo</distro><major_version>2</major_version>")
    report = virt_inspector_report(xml, support_matrix={"gentoo": {"min_major": 1}})
    assert "UNSUPPORTED_OS" not in codes(report)


# --------------------------------------------------------------------------
# Degenerate input
# --------------------------------------------------------------------------


def test_no_os_detected_is_a_blocker():
    report = virt_inspector_report("<operatingsystems/>")
    assert by_code(report, "NO_OS_DETECTED")["severity"] == "blocker"
    assert report["ok"] is False
    assert report["derived"] == {}


def test_multiple_os_warns_and_uses_the_first():
    xml = (
        "<operatingsystems>"
        "<operatingsystem><root>/dev/sda1</root><name>linux</name>"
        "<distro>rhel</distro><major_version>9</major_version><applications/></operatingsystem>"
        "<operatingsystem><root>/dev/sdb1</root><name>linux</name>"
        "<distro>ubuntu</distro><major_version>24</major_version><applications/></operatingsystem>"
        "</operatingsystems>"
    )
    report = virt_inspector_report(xml)
    assert "MULTIPLE_OS_DETECTED" in codes(report)
    assert report["derived"]["suggested_volume_image_properties"]["os_distro"] == "rhel"


def test_malformed_xml_raises_a_clear_error():
    with pytest.raises(ValueError, match="not valid XML"):
        virt_inspector_report("<operatingsystems>")


def test_oversized_input_is_refused():
    with pytest.raises(ValueError, match="over the"):
        virt_inspector_report("<a/>" + " " * (64 * 1024 * 1024))


# --------------------------------------------------------------------------
# Firmware authority: vSphere config.firmware always wins
# --------------------------------------------------------------------------


def test_vsphere_firmware_wins_over_guest_evidence(rhel94):
    """The guest disk is UEFI, but vSphere says BIOS. vSphere decides."""
    report = virt_inspector_report(rhel94, vsphere_firmware="bios")
    fw = report["derived"]["firmware"]
    assert fw["effective"] == "bios"
    assert fw["guest_evidence"] == "uefi"
    assert fw["agree"] is False
    assert fw["source"] == "vsphere config.firmware"
    # ...and it must not quietly tag the volume UEFI anyway.
    assert report["derived"]["volume_image_properties_set_by_kit"] == {}


def test_firmware_disagreement_is_flagged_not_silent(rhel94):
    report = virt_inspector_report(rhel94, vsphere_firmware="bios")
    finding = by_code(report, "FIRMWARE_DISAGREEMENT")
    assert finding["severity"] == "warning"
    assert finding["evidence"]["vsphere_firmware"] == "bios"
    assert finding["evidence"]["guest_firmware"] == "uefi"


def test_firmware_agreement_raises_nothing(rhel94):
    report = virt_inspector_report(rhel94, vsphere_firmware="efi")
    assert "FIRMWARE_DISAGREEMENT" not in codes(report)
    assert report["derived"]["firmware"]["agree"] is True


def test_vsphere_efi_spelling_is_normalised(rhel94):
    for spelling in ("efi", "EFI", "uefi", " Efi "):
        report = virt_inspector_report(rhel94, vsphere_firmware=spelling)
        assert report["derived"]["firmware"]["effective"] == "uefi", spelling


def test_without_vsphere_firmware_the_guest_evidence_is_used(rhel94):
    report = virt_inspector_report(rhel94)
    fw = report["derived"]["firmware"]
    assert fw["effective"] == "uefi"
    assert fw["source"] == "guest disk"
    assert fw["agree"] is True


# --------------------------------------------------------------------------
# Duration estimate
# --------------------------------------------------------------------------


def test_estimate_prefers_used_bytes_over_provisioned(rhel94):
    """The lab VM: 5.4 GiB in use on a 20 GiB disk. Provisioned size is a trap."""
    gib = 1024 ** 3
    on_used = virt_inspector_report(
        rhel94, used_bytes=int(5.4 * gib), provisioned_bytes=20 * gib, transport="proxy"
    )["estimate"]
    on_provisioned = virt_inspector_report(
        rhel94, provisioned_bytes=20 * gib, transport="proxy"
    )["estimate"]

    assert on_used["basis"] == "used_bytes"
    assert on_provisioned["basis"] == "provisioned_bytes"
    assert on_used["copy_seconds"] < on_provisioned["copy_seconds"]
    # Matches the measured 52 s for 5.4 GiB over the proxy transport.
    assert 40 <= on_used["copy_seconds"] <= 70


def test_estimate_includes_v2v_and_overhead(rhel94):
    gib = 1024 ** 3
    with_v2v = virt_inspector_report(rhel94, used_bytes=5 * gib, runs_v2v=True)["estimate"]
    without = virt_inspector_report(rhel94, used_bytes=5 * gib, runs_v2v=False)["estimate"]
    assert with_v2v["v2v_seconds"] == 380
    assert without["v2v_seconds"] == 0
    assert with_v2v["total_seconds"] - without["total_seconds"] == 380
    assert without["overhead_seconds"] == 120


def test_estimate_reports_a_range_and_its_assumptions(rhel94):
    report = virt_inspector_report(rhel94, used_bytes=10 * 1024 ** 3, transport="vddk")
    est = report["estimate"]
    assert est["low_seconds"] < est["total_seconds"] < est["high_seconds"]
    assert est["range_human"]
    assert any("vddk" in a for a in est["assumptions"])
    assert any("virt-v2v" in a for a in est["assumptions"])


def test_estimate_is_unavailable_without_sizes(rhel94):
    est = virt_inspector_report(rhel94)["estimate"]
    assert est["available"] is False
    assert "no disk size supplied" in est["reason"]


def test_transport_changes_the_estimate(rhel94):
    gib = 1024 ** 3
    vddk = virt_inspector_report(rhel94, used_bytes=20 * gib, transport="vddk")["estimate"]
    nfc = virt_inspector_report(rhel94, used_bytes=20 * gib, transport="nfc")["estimate"]
    assert nfc["copy_seconds"] < vddk["copy_seconds"]


def test_throughput_can_be_overridden_for_a_known_site(rhel94):
    est = virt_inspector_report(
        rhel94, used_bytes=10 * 1024 ** 3, transport="vddk",
        throughput_mib_s={"vddk": 500},
    )["estimate"]
    assert est["throughput_mib_s"] == 500


def test_estimate_survives_a_guest_with_no_os():
    report = virt_inspector_report("<operatingsystems/>", used_bytes=1024 ** 3)
    assert report["estimate"]["available"] is True
    assert report["ok"] is False


# --------------------------------------------------------------------------
# Operator-facing suggestions
# --------------------------------------------------------------------------


def test_suggested_properties_surface_as_a_finding(rhel94):
    report = virt_inspector_report(rhel94, vsphere_firmware="efi")
    finding = by_code(report, "SUGGESTED_VOLUME_PROPERTIES")
    assert finding["severity"] == "info"
    assert "os_distro=rhel" in finding["message"]
    assert "openstack volume set" in finding["remediation"]


# --------------------------------------------------------------------------
# Sizes arriving from Ansible
# --------------------------------------------------------------------------


def test_sizes_may_arrive_as_strings_from_ansible(rhel94):
    """set_fact with a Jinja sum yields "5798205850", not an int."""
    est = virt_inspector_report(
        rhel94, used_bytes="5798205850", transport="proxy"
    )["estimate"]
    assert est["available"] is True
    assert est["basis"] == "used_bytes"
    assert 40 <= est["copy_seconds"] <= 70


def test_zero_or_junk_sizes_fall_through_rather_than_divide_by_them(rhel94):
    gib = 1024 ** 3
    for bad in (0, "0", "", "not-a-number", -5):
        est = virt_inspector_report(
            rhel94, used_bytes=bad, provisioned_bytes=20 * gib
        )["estimate"]
        assert est["basis"] == "provisioned_bytes", bad

    none_at_all = virt_inspector_report(rhel94, used_bytes="junk")["estimate"]
    assert none_at_all["available"] is False


def test_guest_filesystem_source_states_that_it_is_a_floor(rhel94):
    est = virt_inspector_report(
        rhel94, used_bytes=5 * 1024 ** 3, used_bytes_source="guest_filesystems"
    )["estimate"]
    caveat = " ".join(est["assumptions"])
    assert "swap" in caveat
    assert "trimmed" in caveat


def test_unknown_source_adds_no_caveat(rhel94):
    est = virt_inspector_report(rhel94, used_bytes=5 * 1024 ** 3)["estimate"]
    assert not any("swap" in a for a in est["assumptions"])


# --------------------------------------------------------------------------
# virt-v2v-inspector dialect
#
# Same guest, different tool. These pin the three things that differ: the
# dialect is detected rather than declared, the measured allocated size beats
# the VMware Tools floor, and the absent package list is reported as absent
# rather than as a clean result.
# --------------------------------------------------------------------------


def test_v2v_dialect_is_detected_from_the_root_element(v2v_rhel94):
    report = virt_inspector_report(v2v_rhel94)
    assert report["inspector"] == "virt-v2v-inspector"


def test_virt_inspector_dialect_is_still_detected(rhel94):
    assert virt_inspector_report(rhel94)["inspector"] == "virt-inspector"


def test_v2v_parses_the_same_guest_facts_as_virt_inspector(v2v_rhel94, rhel94):
    """The OS fields are named identically in both dialects, so they must agree."""
    v2v = virt_inspector_report(v2v_rhel94)["derived"]
    legacy = virt_inspector_report(rhel94)["derived"]
    for key in ("arch", "product_name", "root_device", "osinfo"):
        assert v2v[key] == legacy[key], key
    assert v2v["suggested_volume_image_properties"]["os_distro"] == "rhel"
    assert v2v["suggested_volume_image_properties"]["os_version"] == "9.4"


def test_v2v_disks_are_exposed_with_virtual_and_allocated_sizes(v2v_rhel94):
    disks = virt_inspector_report(v2v_rhel94)["disks"]
    assert [d["index"] for d in disks] == [0, 1]
    assert [d["virtual_size"] for d in disks] == [17179869184, 4294967296]
    assert [d["allocated"] for d in disks] == [5798205850, 45131520]
    assert all(d["allocated_estimated"] for d in disks)
    assert [d["boot_order"] for d in disks] == [1, 2]


def test_virt_inspector_reports_no_disks(rhel94):
    assert virt_inspector_report(rhel94)["disks"] == []


def test_allocated_size_drives_the_estimate(v2v_rhel94):
    est = virt_inspector_report(v2v_rhel94)["estimate"]
    assert est["available"] is True
    assert est["basis"] == "used_bytes"
    # 5798205850 + 45131520, the sum of the allocated extents.
    expected = (5798205850 + 45131520) / float(1024 ** 2) / est["throughput_mib_s"]
    assert est["copy_seconds"] == int(expected)


def test_measured_allocation_beats_the_vmware_tools_floor(v2v_rhel94):
    """The caller's used_bytes is a floor; allocated is measured. Measured wins."""
    est = virt_inspector_report(
        v2v_rhel94, used_bytes=999, used_bytes_source="guest_filesystems"
    )["estimate"]
    caveat = " ".join(est["assumptions"])
    assert "base:allocation" in caveat
    assert "swap" not in caveat
    assert est["copy_seconds"] > 0


def test_virtual_size_fills_in_a_missing_provisioned_size(v2v_rhel94):
    """vCenter is equally authoritative, so it is only a fallback."""
    disks = "<disks><disk index='0'><virtual-size>21474836480</virtual-size></disk></disks>"
    report = virt_inspector_report(minimal_v2v(disks=disks))
    est = report["estimate"]
    assert est["basis"] == "provisioned_bytes"
    assert "20.0 GiB" in " ".join(est["assumptions"])

    # Caller-supplied value is not overwritten.
    est2 = virt_inspector_report(
        minimal_v2v(disks=disks), provisioned_bytes=10 * 1024 ** 3
    )["estimate"]
    assert "10.0 GiB" in " ".join(est2["assumptions"])


def test_missing_allocated_falls_back_rather_than_summing_nothing(v2v_rhel94):
    """get_disk_allocated returns nothing when the NBD server has no base:allocation."""
    disks = "<disks><disk index='0'><virtual-size>21474836480</virtual-size></disk></disks>"
    est = virt_inspector_report(
        minimal_v2v(disks=disks), used_bytes=5 * 1024 ** 3,
        used_bytes_source="guest_filesystems",
    )["estimate"]
    assert est["basis"] == "used_bytes"
    assert "swap" in " ".join(est["assumptions"])


def test_absent_package_list_points_at_the_right_fix(v2v_rhel94):
    """Telling a v2v user to drop --no-applications would send them nowhere."""
    finding = by_code(virt_inspector_report(v2v_rhel94), "PACKAGE_RULES_SKIPPED")
    assert "does not report installed packages" in finding["message"]
    assert "inspector=virt-inspector" in finding["remediation"]
    assert "--no-applications" not in finding["remediation"]


def test_v2v_does_not_claim_cloud_init_is_missing(v2v_rhel94):
    """No package list means unknown, not absent."""
    found = codes(virt_inspector_report(v2v_rhel94))
    assert "NO_CLOUD_INIT" not in found
    assert "NO_QEMU_GA" not in found
    assert "VMWARE_TOOLS_PRESENT" not in found


def test_no_applications_flag_keeps_its_own_message(rhel94):
    stripped = rhel94.replace("<applications>", "<nope>").replace("</applications>", "</nope>")
    finding = by_code(virt_inspector_report(stripped), "PACKAGE_RULES_SKIPPED")
    assert "--no-applications" in finding["remediation"]


def test_v2v_firmware_element_is_used_as_the_guest_evidence(v2v_rhel94):
    report = virt_inspector_report(v2v_rhel94)
    assert report["derived"]["firmware"]["guest_evidence"] == "uefi"
    assert by_code(report, "UEFI_FIRMWARE")["evidence"]["inspector_firmware"] == "uefi"


def test_v2v_firmware_overrides_the_esp_inference():
    """A BIOS verdict from virt-v2v wins over an ESP mountpoint."""
    body = (
        "<mountpoints><mountpoint dev='/dev/sda1'>/boot/efi</mountpoint></mountpoints>"
        "<filesystems><filesystem dev='/dev/sda1'><type>vfat</type></filesystem></filesystems>"
    )
    report = virt_inspector_report(
        minimal_v2v(body=body, firmware="<firmware type='bios'/>")
    )
    firmware = report["derived"]["firmware"]
    assert firmware["guest_evidence"] == "bios"
    assert firmware["effective"] == "bios"
    assert "BIOS_FIRMWARE" in codes(report)
    # The inference is still reported, so a surprising verdict can be checked.
    assert by_code(report, "BIOS_FIRMWARE")["evidence"]["inferred_from_disk"] == "uefi"


def test_vsphere_still_wins_over_the_v2v_firmware_element(v2v_rhel94):
    report = virt_inspector_report(v2v_rhel94, vsphere_firmware="bios")
    assert report["derived"]["firmware"]["effective"] == "bios"
    assert report["derived"]["firmware"]["source"] == "vsphere config.firmware"
    assert "FIRMWARE_DISAGREEMENT" in codes(report)


def test_v2v_warns_that_only_one_root_was_considered(v2v_rhel94):
    finding = by_code(virt_inspector_report(v2v_rhel94), "SINGLE_ROOT_ASSUMED")
    assert finding["severity"] == "info"
    assert finding["evidence"]["root"] == "/dev/sda4"


def test_virt_inspector_does_not_warn_about_single_root(rhel94):
    assert "SINGLE_ROOT_ASSUMED" not in codes(virt_inspector_report(rhel94))


def test_v2v_disk_count_mismatch_still_blocks(v2v_rhel94):
    """Filesystems are reported the same way, so the rule is unchanged."""
    report = virt_inspector_report(v2v_rhel94, expected_disk_count=2)
    assert "DISK_COUNT_MISMATCH" in codes(report)
    assert report["ok"] is False


def test_v2v_btrfs_rule_still_fires():
    body = (
        "<filesystems><filesystem dev='/dev/sda1'><type>btrfs</type></filesystem></filesystems>"
    )
    report = virt_inspector_report(minimal_v2v(body=body), conversion_host_distro="centos")
    assert "FS_UNSUPPORTED_ON_CONVERSION_HOST" in codes(report)


def test_v2v_with_no_operating_system_is_a_blocker():
    xml = "<v2v-inspection><program>virt-v2v-inspector</program></v2v-inspection>"
    report = virt_inspector_report(xml)
    assert report["ok"] is False
    assert "virt-v2v-inspector found no operating system" in by_code(
        report, "NO_OS_DETECTED"
    )["message"]
    assert report["inspector"] == "virt-v2v-inspector"


def test_disk_count_message_names_the_tool_that_ran(v2v_rhel94, rhel94):
    v2v = by_code(virt_inspector_report(v2v_rhel94, expected_disk_count=2),
                  "DISK_COUNT_MISMATCH")
    assert v2v["message"].startswith("virt-v2v-inspector saw")
    # "-a" is virt-inspector syntax; v2v takes the disks positionally.
    assert "-a" not in v2v["remediation"]

    legacy = by_code(virt_inspector_report(rhel94, expected_disk_count=2),
                     "DISK_COUNT_MISMATCH")
    assert legacy["message"].startswith("virt-inspector saw")


def test_estimate_reports_the_bytes_it_used(rhel94):
    est = virt_inspector_report(rhel94, used_bytes=5 * 1024 ** 3,
                                used_bytes_source="guest_filesystems")["estimate"]
    assert est["copy_bytes"] == 5 * 1024 ** 3
    assert est["copy_bytes_source"] == "guest_filesystems"


def test_estimate_copy_bytes_follows_the_allocated_sum(v2v_rhel94):
    est = virt_inspector_report(v2v_rhel94, used_bytes=1)["estimate"]
    assert est["copy_bytes"] == 5798205850 + 45131520
    assert est["copy_bytes_source"] == "nbd_allocation"


def test_provisioned_basis_reports_no_used_bytes_source(rhel94):
    est = virt_inspector_report(rhel94, provisioned_bytes=20 * 1024 ** 3)["estimate"]
    assert est["basis"] == "provisioned_bytes"
    assert est["copy_bytes"] == 20 * 1024 ** 3
    assert est["copy_bytes_source"] is None


# --------------------------------------------------------------------------
# Old virt-v2v output (real capture from 2.4.0 on RHEL 9.4)
#
# Versions this old cannot reach the role - reading an NBD URI needs 2.11.6 -
# but the filter is pure and anyone can point it at a saved file.
# --------------------------------------------------------------------------


@pytest.fixture()
def v2v_old():
    return (FIXTURES / "v2v_inspection_rhel92_no_filesystems.xml").read_text()


def test_old_v2v_output_is_recognised_not_misread(v2v_old):
    report = virt_inspector_report(v2v_old, expected_disk_count=1)
    found = codes(report)
    assert "INSPECTOR_OUTPUT_TRUNCATED" in found
    # The whole point: no invented blocker from absent filesystems.
    assert "DISK_COUNT_MISMATCH" not in found
    assert report["ok"] is True


def test_old_v2v_output_does_not_invent_a_firmware_verdict(v2v_old):
    found = codes(virt_inspector_report(v2v_old))
    assert "FIRMWARE_UNKNOWN" in found
    assert "BIOS_FIRMWARE" not in found
    assert "FIRMWARE_DISAGREEMENT" not in found


def test_old_v2v_output_defers_to_vsphere_firmware(v2v_old):
    report = virt_inspector_report(v2v_old, vsphere_firmware="efi")
    assert report["derived"]["firmware"]["effective"] == "uefi"
    assert "UEFI_FIRMWARE" in codes(report)
    assert "FIRMWARE_UNKNOWN" not in codes(report)
    # No manufactured disagreement against evidence that does not exist.
    assert "FIRMWARE_DISAGREEMENT" not in codes(report)


def test_old_v2v_output_still_yields_sizes_and_os(v2v_old):
    """The parts that are present are still usable."""
    report = virt_inspector_report(v2v_old)
    assert report["disks"][0]["allocated"] == 1457348608
    assert report["disks"][0]["boot_order"] is None  # added after this version
    assert report["estimate"]["copy_bytes"] == 1457348608
    assert report["derived"]["suggested_volume_image_properties"]["os_version"] == "9.2"


def test_current_v2v_output_is_not_flagged_as_truncated(v2v_rhel94):
    assert "INSPECTOR_OUTPUT_TRUNCATED" not in codes(virt_inspector_report(v2v_rhel94))
