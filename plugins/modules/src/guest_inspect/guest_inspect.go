/*
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 *
 * Copyright 2026 Red Hat, Inc.
 *
 */

// guest_inspect exports a VM's disks with nbdkit and runs an inspector
// against them, returning the raw XML together with the vSphere facts that
// only a vCenter session can supply.
//
// Two inspectors are supported, over the same exports:
//
//	virt-inspector      guestfs-tools. Reports every OS it finds, and the
//	                    installed package list, which the cloud-init,
//	                    qemu-guest-agent and VMware-tools rules need.
//	virt-v2v-inspector  virt-v2v. Reports one OS and no packages, but adds
//	                    per-disk virtual and *allocated* sizes, the latter
//	                    measured over NBD base:allocation. That is the real
//	                    figure nbdcopy will move, so it beats the VMware
//	                    Tools in-use estimate the facts carry.
//
// Why one module rather than "start nbdkit" plus "inspect":
// buildNbdkitArgs passes --exit-with-parent, so nbdkit dies with the process
// that spawned it. An Ansible module exits as soon as it prints its JSON, so a
// module that only started nbdkit would leave nothing listening for the next
// task. Owning the whole lifetime in one process also means the snapshot and
// the nbdkit children are torn down on every path out, including the error
// ones - the alternative leaks them on every play that fails halfway.
//
// This is a standalone binary rather than a module_dispatcher symlink because
// it uses module_utils/nbdkit, which reaches module_utils/vmware, which links
// libnbd through cgo. The dispatcher binary must stay free of that.
//
// The module returns XML, not findings. The rules live in the Python filter
// plugin, where they can be unit-tested against recorded XML with no vCenter,
// no nbdkit and no conversion host.
//
// It takes a VMware snapshot. VDDK cannot read the disks of a powered-on VM
// without one (every branch of buildNbdkitArgs passes snapshot=...), so this
// is not a zero-impact read: creating and removing a snapshot costs IO on the
// source VM, and removal can briefly stun it. The snapshot is always removed,
// and the module logs what it is about to do before it does it.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path"
	"strings"
	"time"

	moduleutils "vmware-migration-kit/plugins/module_utils"
	"vmware-migration-kit/plugins/module_utils/ansible"
	"vmware-migration-kit/plugins/module_utils/logger"
	"vmware-migration-kit/plugins/module_utils/nbdkit"
	osmvmware "vmware-migration-kit/plugins/module_utils/vmware"

	"github.com/sirupsen/logrus"
	"github.com/vmware/govmomi"
	"github.com/vmware/govmomi/find"
	"github.com/vmware/govmomi/object"
	"github.com/vmware/govmomi/view"
	"github.com/vmware/govmomi/vim25/mo"
	"github.com/vmware/govmomi/vim25/types"
)

// defaultInspectTimeout bounds the whole run. Without /dev/kvm the libguestfs
// appliance falls back to TCG emulation and inspection takes minutes, so this
// is generous.
const defaultInspectTimeout = 1800

// The inspectors this module knows how to drive.
const (
	inspectorVirtInspector = "virt-inspector"
	inspectorV2vInspector  = "virt-v2v-inspector"
)

// defaultV2vRoot is passed to virt-v2v-inspector as --root.
//
// Its own default is "ask", which prompts on a guest with more than one root
// filesystem. There is no terminal on the other end of an Ansible module, so
// that would sit there until inspect_timeout expired. "first" keeps it
// non-interactive; a dual-boot guest is then reported one OS short, which the
// filter flags rather than hides.
const defaultV2vRoot = "first"

// ModuleArgs are the Ansible module arguments. The names match the existing
// migrate module so the role can reuse the variables it already has.
type ModuleArgs struct {
	User           string                 `json:"user"`
	Password       string                 `json:"password"`
	Server         string                 `json:"server"`
	VmName         string                 `json:"vmname"`
	VddkPath       string                 `json:"vddkpath"`
	Libdir         string                 `json:"libdir"`
	VmwareInsecure bool                   `json:"vmware_insecure"`
	Compression    string                 `json:"compression"`
	CustomPlugin   string                 `json:"custom_nbdkit_plugin"`
	NbdkitOptions  map[string]interface{} `json:"nbdkit_options"`
	NoApplications bool                   `json:"no_applications"`
	InspectTimeout int                    `json:"inspect_timeout"`
	Debug          bool                   `json:"debug"`
	Inspector      string                 `json:"inspector"`
	V2vRoot        string                 `json:"v2v_root"`
}

// DiskFact is what vCenter knows about one disk.
type DiskFact struct {
	Key             int32  `json:"key"`
	Label           string `json:"label"`
	CapacityBytes   int64  `json:"capacity_bytes"`
	DatastorePath   string `json:"datastore_path"`
	ThinProvisioned bool   `json:"thin_provisioned"`
}

// VsphereFacts holds what only a vCenter session can answer, gathered in the
// session this module already has. It replaces what would otherwise be three
// separate vmware_rest round-trips from the playbook.
type VsphereFacts struct {
	Moid             string     `json:"moid"`
	PowerState       string     `json:"power_state"`
	Firmware         string     `json:"firmware"`
	GuestID          string     `json:"guest_id"`
	GuestFullName    string     `json:"guest_full_name"`
	ToolsStatus      string     `json:"tools_status"`
	DiskCount        int        `json:"disk_count"`
	Disks            []DiskFact `json:"disks"`
	ProvisionedBytes int64      `json:"provisioned_bytes"`
	UsedBytes        int64      `json:"used_bytes"`
	UsedBytesSource  string     `json:"used_bytes_source"`
	SnapshotTaken    bool       `json:"snapshot_taken"`
	SnapshotRemoved  bool       `json:"snapshot_removed"`
}

// Response is the Ansible module result.
//
// Inspector is echoed back because the two tools produce different XML
// dialects, and the filter needs to know which one it was handed without
// sniffing the document.
type Response struct {
	Msg       string       `json:"msg"`
	Changed   bool         `json:"changed"`
	Failed    bool         `json:"failed"`
	Xml       string       `json:"xml"`
	Inspector string       `json:"inspector"`
	Facts     VsphereFacts `json:"facts"`
}

func failed(msg string, facts VsphereFacts) Response {
	return Response{Msg: msg, Failed: true, Facts: facts}
}

// resolveVM finds the VM by inventory path when one is given, and by name
// across the whole inventory otherwise.
//
// The path is the fast, unambiguous route, but it is only known once
// export_metadata has dumped guest_info.json (the rest of the kit reads
// hw_folder out of it). A precheck is often the first thing anyone runs, so
// requiring that would be the wrong way round - and there is no usable
// default, since "/ha-datacenter/vm" is the standalone-ESXi layout and a
// vCenter uses "/<datacenter>/vm/<folders...>".
//
// The fallback walks every VirtualMachine from the root folder, so it finds
// VMs at any folder depth in any datacenter. A duplicate name is reported
// rather than guessed at.
func resolveVM(ctx context.Context, client *govmomi.Client, vmPath, vmName string) (*object.VirtualMachine, error) {
	finder := find.NewFinder(client.Client, false)

	if vmPath != "" {
		// path.Join also collapses the "/ha-datacenter/vm/" + "/" + name case
		// that produced a "//" in the lookup.
		vm, err := finder.VirtualMachine(ctx, path.Join(vmPath, vmName))
		if err == nil {
			return vm, nil
		}
		logger.Log.Infof("VM not found at %s (%v), searching the inventory by name",
			path.Join(vmPath, vmName), err)
	}

	m := view.NewManager(client.Client)
	container, err := m.CreateContainerView(ctx, client.ServiceContent.RootFolder,
		[]string{"VirtualMachine"}, true)
	if err != nil {
		return nil, fmt.Errorf("failed to open an inventory view: %w", err)
	}
	defer func() {
		if err := container.Destroy(ctx); err != nil {
			logger.Log.Infof("Failed to destroy the inventory view: %v", err)
		}
	}()

	var vms []mo.VirtualMachine
	if err := container.Retrieve(ctx, []string{"VirtualMachine"}, []string{"name"}, &vms); err != nil {
		return nil, fmt.Errorf("failed to list VMs: %w", err)
	}

	var matches []types.ManagedObjectReference
	for _, vm := range vms {
		if vm.Name == vmName {
			matches = append(matches, vm.Self)
		}
	}

	switch len(matches) {
	case 1:
		return object.NewVirtualMachine(client.Client, matches[0]), nil
	case 0:
		return nil, fmt.Errorf("VM %q was not found anywhere in the inventory of %d VM(s)",
			vmName, len(vms))
	default:
		var paths []string
		for _, ref := range matches {
			if element, err := finder.Element(ctx, ref); err == nil {
				paths = append(paths, element.Path)
			} else {
				paths = append(paths, ref.Value)
			}
		}
		return nil, fmt.Errorf("VM name %q is ambiguous, it matches %d VMs (%s) - "+
			"set vddkpath to the folder of the one you mean",
			vmName, len(matches), strings.Join(paths, ", "))
	}
}

// gatherFacts reads the VM before the snapshot exists, so the figures describe
// the VM rather than the snapshot.
func gatherFacts(ctx context.Context, vddk *osmvmware.VddkConfig) (VsphereFacts, error) {
	facts := VsphereFacts{Moid: vddk.VirtualMachine.Reference().Value}

	var vm mo.VirtualMachine
	props := []string{
		"config.firmware", "config.hardware.device", "runtime.powerState",
		"summary.guest", "guest.disk", "guest.toolsRunningStatus",
	}
	if err := vddk.VirtualMachine.Properties(ctx, vddk.VirtualMachine.Reference(), props, &vm); err != nil {
		return facts, fmt.Errorf("failed to read VM properties: %w", err)
	}

	facts.PowerState = string(vm.Runtime.PowerState)
	if vm.Config != nil {
		facts.Firmware = vm.Config.Firmware
	}
	if vm.Summary.Guest != nil {
		facts.GuestID = vm.Summary.Guest.GuestId
		facts.GuestFullName = vm.Summary.Guest.GuestFullName
	}
	if vm.Guest != nil {
		facts.ToolsStatus = vm.Guest.ToolsRunningStatus
	}

	if vm.Config != nil {
		for _, device := range vm.Config.Hardware.Device {
			disk, ok := device.(*types.VirtualDisk)
			if !ok {
				continue
			}
			d := DiskFact{Key: disk.Key, CapacityBytes: disk.CapacityInBytes}
			if info := disk.GetVirtualDevice().DeviceInfo; info != nil {
				d.Label = info.GetDescription().Label
			}
			if backing, ok := disk.Backing.(*types.VirtualDiskFlatVer2BackingInfo); ok {
				d.DatastorePath = backing.FileName
				if backing.ThinProvisioned != nil {
					d.ThinProvisioned = *backing.ThinProvisioned
				}
			}
			facts.ProvisionedBytes += d.CapacityBytes
			facts.Disks = append(facts.Disks, d)
		}
	}
	facts.DiskCount = len(facts.Disks)

	// In-use bytes from the guest filesystems, via VMware Tools. This is the
	// figure that matters for a duration estimate: nbdcopy runs with
	// --destination-is-zero, so only non-zero data crosses the wire, and on a
	// thin guest that is a fraction of the provisioned size.
	//
	// It is a floor. Swap and unmounted filesystems are not counted, and
	// blocks freed but never trimmed are still non-zero and still copied. The
	// report states that caveat wherever it uses this number.
	//
	// Needs Tools running in a powered-on guest. When it is absent UsedBytes
	// stays zero and the report falls back to the provisioned size, saying so,
	// rather than inventing a figure.
	if vm.Guest != nil {
		for _, d := range vm.Guest.Disk {
			if d.Capacity > 0 {
				facts.UsedBytes += d.Capacity - d.FreeSpace
			}
		}
	}
	if facts.UsedBytes > 0 {
		facts.UsedBytesSource = "guest_filesystems"
	}

	return facts, nil
}

// snapshotDiskPaths returns the datastore path of every disk as it exists in
// the snapshot. These differ from the base disk paths, and they are what
// nbdkit has to be pointed at.
func snapshotDiskPaths(ctx context.Context, vddk *osmvmware.VddkConfig) ([]string, map[string]int64, error) {
	var snapshot mo.VirtualMachineSnapshot
	err := vddk.VirtualMachine.Properties(ctx, vddk.SnapshotReference, []string{"config.hardware"}, &snapshot)
	if err != nil {
		return nil, nil, fmt.Errorf("failed to read snapshot properties: %w", err)
	}

	var paths []string
	sizes := make(map[string]int64)
	for _, device := range snapshot.Config.Hardware.Device {
		disk, ok := device.(*types.VirtualDisk)
		if !ok {
			continue
		}
		backing, ok := disk.Backing.(types.BaseVirtualDeviceFileBackingInfo)
		if !ok {
			continue
		}
		name := backing.GetVirtualDeviceFileBackingInfo().FileName
		paths = append(paths, name)
		sizes[name] = disk.CapacityInBytes
	}
	if len(paths) == 0 {
		return nil, nil, fmt.Errorf("the snapshot exposes no disks")
	}
	return paths, sizes, nil
}

// exportDisks starts one nbdkit per disk and returns their NBD URIs plus a
// stop function. Servers already started are included in the stopper even when
// a later disk fails, so a partial failure leaves nothing running.
func exportDisks(cfg *nbdkit.NbdkitConfig, paths []string, sizes map[string]int64) ([]string, func(), error) {
	var servers []*nbdkit.NbdkitServer
	stop := func() {
		for _, s := range servers {
			if err := s.Stop(); err != nil {
				logger.Log.Infof("Failed to stop nbdkit: %v", err)
			}
		}
		servers = nil
	}

	var uris []string
	for _, path := range paths {
		// A fresh random id per disk: RunNbdKitSocks derives the socket name
		// from it, so a shared one would make every disk collide on one socket.
		r, err := moduleutils.GenRandom(8)
		if err != nil {
			stop()
			return nil, nil, fmt.Errorf("failed to generate a socket id: %w", err)
		}
		cfg.UUID = r
		cfg.DiskSize = sizes[path]

		server, err := cfg.RunNbdKitSocks(path)
		if err != nil {
			stop()
			return nil, nil, fmt.Errorf("failed to export %s: %w", path, err)
		}
		servers = append(servers, server)
		uris = append(uris, server.GetSocketPath())
	}
	return uris, stop, nil
}

// buildInspectorArgs returns the argv for one inspector over every disk.
//
// Passing all of them in a single call matters for both tools: inspecting a
// subset silently hides whatever is on the others.
//
// With debug set both tools get -v -x, which is what libguestfs
// troubleshooting actually needs: -v traces the appliance boot and -x every
// libguestfs call, both on stderr.
//
// Kept separate from runInspector so the argv can be unit-tested without a
// conversion host.
func buildInspectorArgs(tool string, uris []string, noApplications, debug bool, v2vRoot string) []string {
	var args []string

	switch tool {
	case inspectorV2vInspector:
		// -i disk takes the disks as positional arguments, and accepts an NBD
		// URI for each: virt-v2v runs them through nbdkit-nbd-plugin. -if raw
		// says what nbdkit is already exporting, which saves a format probe
		// over the wire.
		//
		// There is no --no-applications here because virt-v2v-inspector never
		// emits an application list at all; the caller's flag is ignored
		// rather than translated, and the filter says so in the report.
		args = append(args, "-i", "disk", "-if", "raw")
		args = append(args, "--root", ansible.DefaultIfEmpty(v2vRoot, defaultV2vRoot))
		if debug {
			args = append(args, "-v", "-x")
		}
		args = append(args, uris...)
		// Explicit, though stdout is also the default.
		args = append(args, "-O", "-")

	default:
		args = append(args, "--format=raw")
		if noApplications {
			args = append(args, "--no-applications")
		}
		if debug {
			args = append(args, "-v", "-x")
		}
		for _, uri := range uris {
			args = append(args, "-a", uri)
		}
	}

	return args
}

// runInspector inspects every disk in one call with the requested tool.
//
// Stderr is captured either way so a failure reports why rather than just an
// exit status.
func runInspector(ctx context.Context, tool string, uris []string, noApplications, debug bool, v2vRoot string) (string, error) {
	args := buildInspectorArgs(tool, uris, noApplications, debug, v2vRoot)

	cmd := exec.CommandContext(ctx, tool, args...)
	// Talk to qemu directly rather than through libvirt, which avoids the
	// SELinux and permission dance around the appliance.
	cmd.Env = append(os.Environ(), "LIBGUESTFS_BACKEND=direct")

	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr

	logger.Log.Infof("Running %s over %d disk(s)", tool, len(uris))
	err := cmd.Run()
	if debug && stderr.Len() > 0 {
		logger.Log.Debugf("%s stderr:\n%s", tool, stderr.String())
	}
	if err != nil {
		return "", fmt.Errorf("%s failed: %w: %s", tool, err, strings.TrimSpace(stderr.String()))
	}
	return stdout.String(), nil
}

// run does the work and returns a Response. It never calls os.Exit, because
// os.Exit skips deferred calls and the snapshot removal and nbdkit teardown
// are deferred.
func run(a ModuleArgs) Response {
	// InitLogger pins InfoLevel, so lift it here or the Debugf calls below
	// (and virt-inspector's -v -x output) are silently dropped.
	if a.Debug {
		logger.Log.SetLevel(logrus.DebugLevel)
		logger.Log.Debugf("Debug logging enabled for %s", a.VmName)
	}

	tool := ansible.DefaultIfEmpty(a.Inspector, inspectorVirtInspector)
	if a.NoApplications && tool == inspectorV2vInspector {
		logger.Log.Infof("no_applications is ignored with %s: it never reports an "+
			"application list, so the package rules cannot run either way", tool)
	}

	timeout := a.InspectTimeout
	if timeout <= 0 {
		timeout = defaultInspectTimeout
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeout)*time.Second)
	defer cancel()

	client, err := osmvmware.VMWareAuth(ctx, a.Server, a.User, a.Password, a.VmwareInsecure)
	if err != nil {
		return failed("Failed to authenticate to vCenter "+a.Server+": "+err.Error(), VsphereFacts{})
	}

	vm, err := resolveVM(ctx, client, a.VddkPath, a.VmName)
	if err != nil {
		return failed(err.Error(), VsphereFacts{})
	}

	vddk := &osmvmware.VddkConfig{
		VirtualMachine:    vm,
		SnapshotReference: types.ManagedObjectReference{},
	}

	facts, err := gatherFacts(ctx, vddk)
	if err != nil {
		return failed(err.Error(), facts)
	}

	// Say it before doing it. A precheck that quietly snapshots a production
	// VM is a surprise nobody should get from something calling itself a
	// read-only check.
	logger.Log.Infof("Taking a VMware snapshot of %s: VDDK cannot read the disks of a "+
		"powered-on VM without one. It is removed when the inspection finishes.", a.VmName)

	if err := vddk.CreateSnapshot(ctx); err != nil {
		return failed("Failed to create the snapshot: "+err.Error(), facts)
	}
	facts.SnapshotTaken = true

	// Idempotent so it can be called explicitly on the happy path and still be
	// deferred as a safety net. A fresh context: the deferred call may run
	// after ctx has timed out, and the snapshot must come off regardless.
	snapshotRemoved := false
	removeSnapshot := func() {
		if snapshotRemoved {
			return
		}
		if err := vddk.RemoveSnapshot(context.Background()); err != nil {
			logger.Log.Infof("FAILED TO REMOVE SNAPSHOT %s on %s: %v - remove it by hand",
				vddk.SnapshotReference.Value, a.VmName, err)
			return
		}
		snapshotRemoved = true
	}
	defer removeSnapshot()

	paths, sizes, err := snapshotDiskPaths(ctx, vddk)
	if err != nil {
		return failed(err.Error(), facts)
	}

	cfg := &nbdkit.NbdkitConfig{
		User:         a.User,
		Password:     a.Password,
		Server:       a.Server,
		Libdir:       ansible.DefaultIfEmpty(a.Libdir, "/usr/lib/vmware-vix-disklib"),
		VmName:       a.VmName,
		Compression:  ansible.DefaultIfEmpty(a.Compression, "fastlz"),
		UseSocks:     true,
		Insecure:     a.VmwareInsecure,
		CustomPlugin: a.CustomPlugin,
		VddkConfig:   vddk,
		Options:      a.NbdkitOptions,
	}

	uris, stop, err := exportDisks(cfg, paths, sizes)
	if err != nil {
		return failed(err.Error(), facts)
	}
	// Deferred after removeSnapshot, so LIFO runs it first. That order is
	// required: nbdkit holds the snapshot disks open, and removing the
	// snapshot underneath it blocks.
	defer stop()

	xml, err := runInspector(ctx, tool, uris, a.NoApplications, a.Debug, a.V2vRoot)
	if err != nil {
		return failed(err.Error(), facts)
	}

	// Tear down in order here too, so the response reports what really
	// happened rather than what is about to happen.
	stop()
	removeSnapshot()
	facts.SnapshotRemoved = snapshotRemoved

	return Response{
		Msg: fmt.Sprintf("Inspected %s across %d disk(s) with %s", a.VmName, len(uris), tool),
		// Nothing persists: the snapshot is gone and nbdkit is stopped.
		Changed:   false,
		Xml:       xml,
		Inspector: tool,
		Facts:     facts,
	}
}

func exitJSON(r Response) {
	out, err := json.Marshal(r)
	if err != nil {
		out = []byte(`{"msg": "invalid response object", "failed": true}`)
		r.Failed = true
	}
	fmt.Println(string(out))
	if r.Failed {
		os.Exit(1)
	}
	os.Exit(0)
}

func main() {
	if len(os.Args) != 2 {
		exitJSON(failed("No argument file provided", VsphereFacts{}))
	}
	text, err := os.ReadFile(os.Args[1])
	if err != nil {
		exitJSON(failed("Could not read configuration file: "+os.Args[1], VsphereFacts{}))
	}
	var a ModuleArgs
	if err := json.Unmarshal(text, &a); err != nil {
		exitJSON(failed("Configuration file not valid JSON: "+os.Args[1], VsphereFacts{}))
	}
	for field, v := range map[string]string{
		"server": a.Server, "user": a.User, "password": a.Password, "vmname": a.VmName,
	} {
		if v == "" {
			exitJSON(failed(field+" is required", VsphereFacts{}))
		}
	}
	// Reject an unknown inspector here rather than letting exec.Command fail
	// with "executable file not found", which reads like a missing package
	// when it is really a typo in the playbook.
	switch a.Inspector {
	case "", inspectorVirtInspector, inspectorV2vInspector:
	default:
		exitJSON(failed(fmt.Sprintf("inspector must be %q or %q, got %q",
			inspectorVirtInspector, inspectorV2vInspector, a.Inspector), VsphereFacts{}))
	}

	r, err := moduleutils.GenRandom(8)
	if err != nil {
		exitJSON(failed("Failed to generate a log id", VsphereFacts{}))
	}
	logger.InitLogger("/tmp/osm-guest-inspect-" + moduleutils.SafeVmName(a.VmName) + "-" + r + ".log")

	exitJSON(run(a))
}
