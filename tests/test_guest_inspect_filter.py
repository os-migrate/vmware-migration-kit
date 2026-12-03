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
