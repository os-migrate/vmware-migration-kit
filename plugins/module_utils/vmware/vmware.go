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
 * Copyright 2024 Red Hat, Inc.
 *
 */

package vmware

import (
	"context"
	"crypto/sha1"
	"crypto/tls"
	"encoding/xml"
	"errors"
	"fmt"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
	"vmware-migration-kit/plugins/module_utils/logger"

	"github.com/vmware/govmomi"
	"github.com/vmware/govmomi/object"
	"github.com/vmware/govmomi/vim25/methods"
	"github.com/vmware/govmomi/vim25/mo"
	"github.com/vmware/govmomi/vim25/types"
	"libguestfs.org/libnbd"
)

type VddkConfig struct {
	VirtualMachine    *object.VirtualMachine
	SnapshotReference types.ManagedObjectReference
	DiskKey           int32
}

// DiskTarget represents a disk target device in the XML
type DiskTarget struct {
	Dev string `xml:"dev,attr"`
	Bus string `xml:"bus,attr"`
}

type DiskSource struct {
	File string `xml:"file,attr"`
}

// DiskDevice represents a disk device in the XML
type DiskDevice struct {
	Type   string     `xml:"type,attr"`
	Device string     `xml:"device,attr"`
	Source DiskSource `xml:"source"`
	Target DiskTarget `xml:"target"`
}

// Devices represents the devices section in the XML
type Devices struct {
	Disks []DiskDevice `xml:"disk"`
}

// Domain represents the root domain element in the virsh XML output
type Domain struct {
	XMLName xml.Name `xml:"domain"`
	Type    string   `xml:"type,attr"`
	Name    string   `xml:"name"`
	Memory  int64    `xml:"memory"`
	Devices Devices  `xml:"devices"`
}

const maxChunkSize = 64 * 1024 * 1024

func VMWareAuth(ctx context.Context, server string, user string, password string, insecureSkipVerify bool) (*govmomi.Client, error) {
	u, err := url.Parse("https://" + server + "/sdk")
	if err != nil {
		return nil, fmt.Errorf("invalid vCenter server %q: %w", server, err)
	}
	ProcessUrl(u, user, password)
	if insecureSkipVerify {
		logger.Log.Warnf("TLS certificate verification is disabled for VMware client")
	}
	c, err := govmomi.NewClient(ctx, u, insecureSkipVerify)
	if err != nil {
		logger.Log.Infof("Failed to authenticate to VMware client %v", err)
		return nil, err
	}
	// Start a goroutine to keep the session alive
	go func() {
		ticker := time.NewTicker(5 * time.Minute)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				// If the migration ends, stop the goroutine
				logger.Log.Infof("Keep-alive goroutine stopping.")
				return
			case <-ticker.C:
				// Create local context for keep-alive call. The API call is cancelled in 5 segundos so it doesn't hang indefinitely.
				kaCtx, kaCancel := context.WithTimeout(context.Background(), 5*time.Second)
				logger.Log.Infof("KEEP-ALIVE: Session refreshed via goroutine.")
				// With UserSession, we just need to call it to refresh the session
				_, err := c.SessionManager.UserSession(kaCtx)
				if err != nil {
					logger.Log.Errorf("KEEP-ALIVE FAILED: %v", err)
				}
				kaCancel()
			}
		}
	}()
	return c, nil
}

func ProcessUrl(u *url.URL, user string, password string) {
	if user != "" {
		u.User = url.UserPassword(user, password)
	}
}

func GetThumbprint(host string, port string, insecureSkipVerify bool) (string, error) {
	if insecureSkipVerify {
		logger.Log.Warnf("TLS certificate verification is disabled while retrieving VMware thumbprint")
	}

	config := tls.Config{
		InsecureSkipVerify: insecureSkipVerify,
		MinVersion:         tls.VersionTLS12,
	}
	if port == "" {
		port = "443"
	}

	conn, err := tls.Dial("tcp", fmt.Sprintf("%s:%s", host, port), &config)
	if err != nil {
		return "", err
	}
	defer func() {
		if err := conn.Close(); err != nil {
			logger.Log.Infof("Failed to close connection: %v", err)
		}
	}()

	if len(conn.ConnectionState().PeerCertificates) == 0 {
		logger.Log.Infof("No certificates found")
		return "", errors.New("no certificates found")
	}

	certificate := conn.ConnectionState().PeerCertificates[0]
	sha1Bytes := sha1.Sum(certificate.Raw)

	thumbprint := make([]string, len(sha1Bytes))
	for i, b := range sha1Bytes {
		thumbprint[i] = fmt.Sprintf("%02X", b)
	}

	return strings.Join(thumbprint, ":"), nil
}

// DetectWindowsFromStrings checks if the guest OS is Windows based on VMware guest info strings
func DetectWindowsFromStrings(guestFullName, guestId string) bool {
	fullName := strings.ToLower(guestFullName)
	id := strings.ToLower(guestId)

	return strings.Contains(fullName, "windows") ||
		strings.Contains(fullName, "microsoft") ||
		strings.Contains(id, "windows") ||
		strings.Contains(id, "microsoft")
}

// DetectRhelCentosFromStrings checks if the guest OS is RHEL/CentOS 8+ based on VMware guest info strings
func DetectRhelCentosFromStrings(guestFullName, guestId string) bool {
	fullName := strings.ToLower(guestFullName)
	id := strings.ToLower(guestId)

	isRhelCentos := strings.Contains(fullName, "red hat") ||
		strings.Contains(fullName, "centos") ||
		strings.Contains(fullName, "rhel") ||
		strings.Contains(id, "rhel") ||
		strings.Contains(id, "centos")

	if !isRhelCentos {
		return false
	}

	return strings.Contains(fullName, "8") ||
		strings.Contains(fullName, "9") ||
		strings.Contains(id, "8") ||
		strings.Contains(id, "9")
}

// DetectLinuxFromStrings checks if the guest OS is Linux based on VMware guest info strings
func DetectLinuxFromStrings(guestFullName, guestId string) bool {
	fullName := strings.ToLower(guestFullName)
	id := strings.ToLower(guestId)

	return strings.Contains(fullName, "linux") || strings.Contains(id, "linux")
}

func (v *VddkConfig) IsWindowsFamily(ctx context.Context) (bool, error) {
	var vmConfig mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.guestFullName", "config.guestId"}, &vmConfig)
	if err != nil {
		return false, fmt.Errorf("failed to retrieve VM properties: %w", err)
	}
	logger.Log.Infof("Guest Full name: %v", vmConfig.Config.GuestFullName)
	logger.Log.Infof("Guest ID: %v", vmConfig.Config.GuestId)

	result := DetectWindowsFromStrings(vmConfig.Config.GuestFullName, vmConfig.Config.GuestId)
	if !result {
		logger.Log.Infof("No Windows OS found in Guest Full name or ID strings...")
	}
	return result, nil
}

func (v *VddkConfig) IsRhelCentosFamily(ctx context.Context) (bool, error) {
	var vmConfig mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.guestFullName", "config.guestId"}, &vmConfig)
	if err != nil {
		return false, fmt.Errorf("failed to retrieve VM properties: %w", err)
	}

	logger.Log.Infof("Guest Full name: %v", vmConfig.Config.GuestFullName)
	logger.Log.Infof("Guest ID: %v", vmConfig.Config.GuestId)

	result := DetectRhelCentosFromStrings(vmConfig.Config.GuestFullName, vmConfig.Config.GuestId)
	if result {
		logger.Log.Infof("Detected RHEL/CentOS family (8 or newer).")
	} else {
		logger.Log.Infof("No RHEL/CentOS 8+ family detected.")
	}
	return result, nil
}

func (v *VddkConfig) IsLinuxFamily(ctx context.Context) (bool, error) {
	var vmConfig mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.guestFullName", "config.guestId"}, &vmConfig)
	if err != nil {
		return false, fmt.Errorf("failed to retrieve VM properties: %w", err)
	}

	logger.Log.Infof("Guest Full name: %v", vmConfig.Config.GuestFullName)
	logger.Log.Infof("Guest ID: %v", vmConfig.Config.GuestId)

	result := DetectLinuxFromStrings(vmConfig.Config.GuestFullName, vmConfig.Config.GuestId)
	if result {
		logger.Log.Infof("Detected Linux family.")
	} else {
		logger.Log.Infof("No Linux OS detected in Guest Full name or ID.")
	}
	return result, nil
}

func (v *VddkConfig) PowerOffVM(ctx context.Context) error {
	powerState, err := v.VirtualMachine.PowerState(ctx)
	if err != nil {
		return err
	}
	if powerState == types.VirtualMachinePowerStatePoweredOff {
		logger.Log.Infof("VM is already off, skipping...")
		return nil
	} else {
		logger.Log.Infof("Shutting down the VM...")
		err = v.VirtualMachine.ShutdownGuest(ctx)
		if err != nil {
			return err
		}
		err = v.VirtualMachine.WaitForPowerState(ctx, types.VirtualMachinePowerStatePoweredOff)
		if err != nil {
			return err
		}
	}
	return nil
}

func (v *VddkConfig) CreateSnapshot(ctx context.Context) error {
	task, err := v.VirtualMachine.CreateSnapshot(ctx, "osm-snap", "OS Migrate snapshot.", false, false)
	if err != nil {
		logger.Log.Infof("Failed to create snapshot: %v", err)
		return err
	}
	info, err := task.WaitForResult(ctx)
	if err != nil {
		logger.Log.Infof("Timeout to create snapshot: %v", err)
		return err
	}

	v.SnapshotReference = info.Result.(types.ManagedObjectReference)
	logger.Log.Infof("Snapshot created: %s", v.SnapshotReference.Value)
	return nil
}

func (v *VddkConfig) RemoveSnapshot(ctx context.Context) error {
	consolidate := true
	task, err := v.VirtualMachine.RemoveSnapshot(ctx, v.SnapshotReference.Value, false, &consolidate)
	if err != nil {
		logger.Log.Infof("Failed to remove snapshot: %v", err)
		return err
	}
	_, err = task.WaitForResult(ctx)
	if err != nil {
		logger.Log.Infof("Timeout to remove snapshot: %v", err)
		return err
	}
	logger.Log.Infof("Snapshot removed: %s", v.SnapshotReference.Value)
	return nil
}

func GetDiskKeys(ctx context.Context, v *object.VirtualMachine) ([]int32, error) {
	var diskKeys []int32
	var vm mo.VirtualMachine
	err := v.Properties(ctx, v.Reference(), []string{"config.hardware.device"}, &vm)
	if err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return nil, err
	}
	for _, device := range vm.Config.Hardware.Device {
		if virtualDisk, ok := device.(*types.VirtualDisk); ok {
			diskKeys = append(diskKeys, virtualDisk.Key)
		}
	}
	return diskKeys, nil
}

func GetDatastoreNameForDiskKey(ctx context.Context, v *object.VirtualMachine, diskKey int32) (string, error) {
	var getDatastoreName = func(aFileName string) string {
		result := ""
		re := regexp.MustCompile(`\[(.*?)\]`)
		match := re.FindStringSubmatch(aFileName)
		if len(match) > 1 {
			result = match[1]
		}
		return result
	}
	var datastoreName string
	var vm mo.VirtualMachine
	err := v.Properties(ctx, v.Reference(), []string{"config.hardware.device"}, &vm)
	if err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return "", err
	}
	for _, device := range vm.Config.Hardware.Device {
		if virtualDisk, ok := device.(*types.VirtualDisk); ok {
			if virtualDisk.Key == diskKey {
				fileName := virtualDisk.Backing.(types.BaseVirtualDeviceFileBackingInfo).GetVirtualDeviceFileBackingInfo().FileName
				datastoreName = getDatastoreName(fileName)
			}
		}
	}
	return datastoreName, nil
}

func (v *VddkConfig) GetDiskKey(ctx context.Context) (int32, error) {
	var diskKeys int32
	var vm mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.hardware.device"}, &vm)
	if err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return -1, err
	}
	for _, device := range vm.Config.Hardware.Device {
		if virtualDisk, ok := device.(*types.VirtualDisk); ok {
			if virtualDisk.Key == v.DiskKey {
				diskKeys = virtualDisk.Key
			}
		}
	}
	return diskKeys, nil
}

func (v *VddkConfig) GetDiskSizes(ctx context.Context) (map[string]int64, error) {
	var conf mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.hardware.device"}, &conf)
	if err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return nil, fmt.Errorf("failed to retrieve VM properties: %w", err)
	}

	diskSizes := make(map[string]int64)
	for _, device := range conf.Config.Hardware.Device {
		if disk, ok := device.(*types.VirtualDisk); ok {
			diskSizes[strconv.Itoa(int(disk.Key))] = disk.CapacityInKB
		}
	}

	return diskSizes, nil
}

func (v *VddkConfig) GetCBTChangeID(ctx context.Context) (string, error) {
	var conf mo.VirtualMachine
	err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config"}, &conf)
	if err != nil {
		logger.Log.Infof("Failed to get VM config: %v", err)
		return "", err
	}
	// Check if CBT is enabled
	if conf.Config.ChangeTrackingEnabled == nil || !*conf.Config.ChangeTrackingEnabled {
		return "", nil
	} else {
		logger.Log.Infof("CBT is enabled")
	}
	var b mo.VirtualMachineSnapshot
	err = v.VirtualMachine.Properties(ctx, v.SnapshotReference.Reference(), []string{"config.hardware"}, &b)
	if err != nil {
		logger.Log.Infof("Failed to get Snapshot info for osm-snap: %v", err)
		return "", fmt.Errorf("failed to get Snapshot info for osm-snap: %s", err)
	}

	var disk *types.VirtualDisk
	for _, device := range conf.Config.Hardware.Device {
		if d, ok := device.(*types.VirtualDisk); ok && d.Key == v.DiskKey {
			disk = d
			break
		}
	}
	var changeId *string
	for _, vd := range b.Config.Hardware.Device {
		d := vd.GetVirtualDevice()
		if d.Key != disk.Key {
			continue
		}
		if b, ok := d.Backing.(*types.VirtualDiskFlatVer2BackingInfo); ok {
			changeId = &b.ChangeId
			break
		}
		if b, ok := d.Backing.(*types.VirtualDiskSparseVer2BackingInfo); ok {
			changeId = &b.ChangeId
			break
		}
		if b, ok := d.Backing.(*types.VirtualDiskRawDiskMappingVer1BackingInfo); ok {
			changeId = &b.ChangeId
			break
		}
		if b, ok := d.Backing.(*types.VirtualDiskRawDiskVer2BackingInfo); ok {
			changeId = &b.ChangeId
			break
		}
		logger.Log.Infof("disk %d has backing info without .ChangeId: %t", disk.Key, d.Backing)
		return "", fmt.Errorf("disk %d has backing info without .ChangeId: %t", disk.Key, d.Backing)
	}
	if changeId == nil || *changeId == "" {
		logger.Log.Infof("CBT is not enabled on disk %d", disk.Key)
		return "", fmt.Errorf("CBT is not enabled on disk %d", disk.Key)
	}

	return *changeId, nil
}

func (v *VddkConfig) SyncChangedDiskData(ctx context.Context, targetPath, changeID, sock string) error {
	// Fetch VM configuration
	var vmConfig mo.VirtualMachine
	if err := v.VirtualMachine.Properties(ctx, v.VirtualMachine.Reference(), []string{"config.hardware.device"}, &vmConfig); err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return fmt.Errorf("failed to retrieve VM properties: %w", err)
	}
	var diskKey int32
	var diskSize int64
	for _, device := range vmConfig.Config.Hardware.Device {
		if disk, ok := device.(*types.VirtualDisk); ok {
			if disk.Key == v.DiskKey {
				diskKey = disk.Key
				diskSize = disk.CapacityInBytes
				break
			}
		}
	}
	if diskSize == 0 {
		logger.Log.Infof("Failed to determine disk size or locate target disk")
		return fmt.Errorf("failed to determine disk size or locate target disk")
	}
	file, err := os.OpenFile(targetPath, os.O_WRONLY|os.O_EXCL|syscall.O_DIRECT, 0644)
	if err != nil {
		logger.Log.Infof("Failed to open target file %s: %v", targetPath, err)
		return fmt.Errorf("failed to open target file %s: %w", targetPath, err)
	}
	defer func() {
		if err := file.Close(); err != nil {
			logger.Log.Infof("Failed to close file: %v", err)
		}
	}()

	nbd, err := libnbd.Create()
	if err != nil {
		logger.Log.Infof("Failed to initialize NBD: %v", err)
		return fmt.Errorf("failed to initialize NBD: %w", err)
	}
	defer func() {
		if err := nbd.Close(); err != nil {
			logger.Log.Infof("Failed to close NBD: %v", err)
		}
	}()

	if sock != "" {
		if err := nbd.ConnectUri(sock); err != nil {
			logger.Log.Infof("Failed to set export name: %v", err)
			return fmt.Errorf("failed to set export name: %w", err)
		}
	} else {
		if err := nbd.ConnectUri("nbd://localhost"); err != nil {
			logger.Log.Infof("Failed to connect to NBD server: %v", err)
			return fmt.Errorf("failed to connect to NBD server: %w", err)
		}
	}
	startOffset := int64(0)
	for {
		query := types.QueryChangedDiskAreas{
			This:        v.VirtualMachine.Reference(),
			Snapshot:    &v.SnapshotReference,
			DeviceKey:   diskKey,
			StartOffset: startOffset,
			ChangeId:    changeID,
		}
		result, err := methods.QueryChangedDiskAreas(ctx, v.VirtualMachine.Client(), &query)
		if err != nil {
			logger.Log.Infof("Failed to query changed disk areas: %v", err)
			return fmt.Errorf("failed to query changed disk areas: %w", err)
		}
		changedAreas := result.Returnval.ChangedArea
		if len(changedAreas) == 0 {
			break
		}
		for _, area := range changedAreas {
			offset := area.Start
			for offset < area.Start+area.Length {
				chunkSize := area.Length - (offset - area.Start)
				if chunkSize > maxChunkSize {
					chunkSize = maxChunkSize
				}
				// Read data from NBD
				buffer := make([]byte, chunkSize)
				if err := nbd.Pread(buffer, uint64(offset), nil); err != nil {
					logger.Log.Infof("Failed to read data from NBD: %v", err)
					return fmt.Errorf("failed to read data from NBD: %w", err)
				}
				if _, err := file.WriteAt(buffer, offset); err != nil {
					logger.Log.Infof("Failed to write data to target file: %v", err)
					return fmt.Errorf("failed to write data to target file: %w", err)
				}
				offset += chunkSize
			}
		}
		startOffset = result.Returnval.StartOffset + result.Returnval.Length
		if startOffset >= diskSize {
			break
		}
	}
	return nil
}

func GetDiskTargets(ctx context.Context, v *object.VirtualMachine) ([]DiskDevice, error) {
	/*
		Determine disk targets by parsing the VM's hardware configuration and mapping disk
		devices to their respective controllers to identify bus types.
		This approach avoids reliance on guest OS tools and provides a more accurate representation
		of the disk layout as seen by the hypervisor, which is crucial
		for ensuring correct device naming and functionality post-migration.
		virtio: vda/vdb, SCSI: sda/sdb, IDE: hda/hdb
	*/
	var vm mo.VirtualMachine
	err := v.Properties(ctx, v.Reference(), []string{"config.hardware.device"}, &vm)
	if err != nil {
		logger.Log.Infof("Failed to retrieve VM properties: %v", err)
		return nil, fmt.Errorf("failed to retrieve VM properties: %w", err)
	}

	controllerMap := make(map[int32]string)
	for _, device := range vm.Config.Hardware.Device {
		baseDevice := device.GetVirtualDevice()

		switch device.(type) {
		case *types.VirtualSCSIController, *types.VirtualLsiLogicController, *types.VirtualLsiLogicSASController, *types.VirtualBusLogicController, *types.ParaVirtualSCSIController:
			controllerMap[baseDevice.Key] = "scsi"
		case *types.VirtualSATAController:
			controllerMap[baseDevice.Key] = "sata"
		case *types.VirtualIDEController:
			controllerMap[baseDevice.Key] = "ide"
		case *types.VirtualNVMEController:
			controllerMap[baseDevice.Key] = "nvme"
		}
	}
	diskIndex := 0
	var diskDevices []DiskDevice
	for _, device := range vm.Config.Hardware.Device {
		if disk, ok := device.(*types.VirtualDisk); ok {
			baseDevice := disk.GetVirtualDevice()
			// 'a' ASCII value is 97
			driveLetter := string(rune(97 + diskIndex))
			devName := "sd" + driveLetter

			busType := "scsi" // Default fallback
			parentKey := baseDevice.ControllerKey
			if mappedBus, exists := controllerMap[parentKey]; exists {
				busType = mappedBus
			}
			switch busType {
			case "ide":
				devName = "hd" + driveLetter
			case "nvme", "virtio":
				devName = "vda"
			}
			logger.Log.Infof("Disk device found - Key: %d, DevName: %s, BusType: %s", disk.Key, devName, busType)
			diskIndex++
			diskDevices = append(diskDevices, DiskDevice{
				Type:   "file",
				Device: "disk",
				Source: DiskSource{}, // Source is not needed for target mapping
				Target: DiskTarget{
					Dev: devName,
					Bus: busType,
				},
			})
			logger.Log.Infof("Mapped disk key %d to device %s on bus %s", disk.Key, devName, busType)
		}
	}
	return (diskDevices), nil
}

func WriteDomainXML(diskDevices []DiskDevice, vmName string) (string, error) {
	domain := Domain{
		Type:   "kvm",
		Name:   vmName,
		Memory: 2 * 1024 * 1024, // Set a default memory size (2GB) for the domain XML
		Devices: Devices{
			Disks: diskDevices,
		},
	}
	logger.Log.Infof("Constructed domain struct for XML generation: %+v", domain)
	xmlData, err := xml.MarshalIndent(domain, "", "  ")
	if err != nil {
		logger.Log.Infof("Failed to marshal domain XML: %v", err)
		return "", fmt.Errorf("failed to marshal domain XML: %w", err)
	}
	logger.Log.Infof("Marshalled domain XML: %s", string(xmlData))
	xmlFilePath := fmt.Sprintf("/tmp/%s-domain.xml", vmName)
	xmlContent := []byte(xml.Header + string(xmlData))

	err = os.WriteFile(xmlFilePath, xmlContent, 0644)
	if err != nil {
		logger.Log.Infof("Failed to write domain XML file: %v", err)
		return "", fmt.Errorf("failed to write domain XML file: %w", err)
	}

	logger.Log.Infof("Domain XML written to: %s", xmlFilePath)
	return xmlFilePath, nil
}
