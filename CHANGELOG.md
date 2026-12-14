# Changelog

## v1.0.0

This release the cut the following:

Migration from VMware - VCenter (7 and 8) for a Linux Operation system (Ubuntu-server, CentOS 8/9 and RHEL 8/9) with a conversion host in the OpenStack destination cloud and virt-v2v.

Release features:

- Migration from VCenter to OpenStack with virt-v2v and a conversion host
- Network mapping between VMware and OpenStack cloud
- Finding of the best match flavor or flavor creation
- Persistent macadresses
- Discover VMware hosts for futher data interpretation in the futur.

## v1.0.1

Publish Openstack Volume modules.

## v1.2.0

Improve stability.
Fix issues:

- add network_config for rhel nics
- do not failed migration if vmware tools is not installed
- multi nics & disks support

## v1.2.1

This minor release fix:

- expose vddk path to the migrate module
- extract vddk path from guest info
- do not use network_info.json for extracting mac addresses only

## v1.2.2

## v1.2.3

Move playbook migration.yml to playbooks directory so the form os_migrate.vmware_migration_kit.migration could use to call the migration.

## v1.2.4

This minor release fix a bug when after the migration the volume was not detached correctly due to hardcoded value.

## v1.2.5

## v1.2.6

Extend network_config for all Linux distributions.

## v1.2.7

This release adds:

- logrus for a better logging stream
- the golang binary is now logging to the stdout as well
- the migration log files are now uniq per migration with vm-name and random string
- the nbdkit server can use socket rather than only uri, it allows to spawn severals migration workflow for a single conversion host.

## v1.2.8

This minor release includes:

- Bug fix when a virtual machine has more than one disk and the CBT migration is enable.
- Bug fix when the CBT data sync use the socket.
- A way to handle better the CBT option in the import_workloads role: the migration can be run several time, if the correct flags is set the CBT sync will be done or skip if not provided.
- Set volume metadata to specified if the volume has been converted: The conversion can happen only once, so if true, then we should leave and skip the volume as soon as possible.
- Add new module: volume_metadata_info to get the information of the volume (converted or not)

## v1.3.1

This minor release adds:

- support of key_name for instance creation
- setup requirements for migrator host

## v1.3.2

This release includes minor fixes:

- Set default variables in order to make roles independent
- Add support for Windows srv 2K22
- Update requirements and checks for virtio-win min version

## v1.3.3

This minor release fix become for AEE in the requirements steps.

## v1.3.5

Publish v1.3.5 (skipping 1.3.4 tag, because it's already published in Ansible Galaxy).
This release includes severals fixes to improve performance:

- A dedicated Go ansible module for OpenStack instance creation, which aims to fix timeout issue with the legacy module
- Buffer scan improvement when the Migration code tries to read large chunk of bytes
- Minor nits in the Ansible code.

## v2.0.0

This release includes major refactoring for the collection (path), Golang linter and tests and Makefile for the builds.

## v2.0.2

This release includes fixes for Ansible Automation Hub and Python 2.7 linters.

## v2.0.3

This minor release includes fixes for Ansible Galaxy & automation hub + a way to boot instance with existing Cinder volume.

## v2.0.4

This minor release includes changelog update and support section in the README.md

## v2.0.5

This minor release removes unused playbooks

## v2.0.6

This release is the latest minor release before cuting the dependency to Openstack.cloud.

This release include new binaries and Gophercloud binding instead of Openstack.cloud modules.
The Golang binaries has been reorg as well with correct documentation and Ansible-tests.

## v2.0.7

Minor release which removes unused import_image module and fix AEE push

## v2.0.8

- Fix bug when Vm name contains wrong chars

## v2.0.9

- Minor fix to create_instance task for AAP compatibility

## v2.1.0

- Cut dependencies with uncertified collections

## v2.1.2

- Documentation refactoring
- Bug fix for neutron port creation

## v2.1.3

- Fix build script

## v2.1.4

- Fix regression with mac address export
- Fix legacy virt-v2v workflow
- Improve virtio-win check

## v2.1.5

- Run sanity test on each required versions of python
- Remove f-strings for python retrocompatibility
- Add future import and metaclass boilerplate
- Update readme links

## v2.1.6

- Add ability to define server and volume AZ as well as volume types for cinder volumes
- Expose extra options and first boot script to virt-v2v conversion step

## v2.1.7

- Fix sanity checks for documentation

## v2.1.8

- Reset guest_nic and guest_mac variable
- Add support for destination volumes that are not zerored
- map clear errors for mapped network errors

## v2.1.9

- Implement concurrent keep-alive to prevent NotAuthenticated
- Pass user_data and convert UserData from a string to byte array
- Update certification to call reusable workflow
- Allow to use Fixed IP address for neutron port creation
- Add unit tests for ansible module_utils
- Add bindep file to the root directory of the collection
- Check GO binaries before the migration
- Add prelude role as dependency to the conversion_host role
- Expose subnet on port creation

## v2.2.0

- Remove src from sanity check in build-prod cleanup

## v2.2.1

- Add AGENTS.md file for AI agent guidelines
- remove parseable which is now not allowed

## v2.2.2

- Add unit tests for openstack and vmware modules
- Remove useless dep in bindep files
- test: add unit tests for nbdkit module
- test: add unit tests for utils.go
- Extend fake openstack server to support more services
- Update port device and status metadata when needed
- Normalize v2/ path when gophercloud send weird uri
- Move AEE base image to ubi 9.7
- Upgrade go version and golintci job
- test: integration tests for new srv.go capabilites
- Update check jobs with new go version
- Enhance mock server and integration tests coverage
- Mock updates

## v2.2.3

- Remove fake server binary
- update go-tests to check if binaries are found in test folder
- update for gostack integration
- Fix pre-checks to work with AAP Execution Environments

## v2.2.4

- Implementation of the binary dispatcher
- fix: cinder vol mismatch over SafeVmName logic
- Bump ansible core greater than 2.16
- filter at port creation when use_fixed_ips is set 
- Use portgroup_key instead of summary for network mapping
- Make source/destination cloud insecure connection configurable

## v2.2.5

- Bump UBI9 image and vmware.vmware collection
- Clean Makefile since multicall needs the delete_ modules
- Add file system installed accross multiple disks support

## v2.2.6

- fix: write heat-stack-info.txt from Go module at the configured dir
- Add security workflow with Claude workflow
- Remove clean-build-pro which is not needed anymore and fix missing EOF

## v2.2.7

- Clean sanity tests for prod only

## v2.3.0

- Add custom nbdkit plugin support to bypass the VMware VDDK plugin
- Expose nbdkit and nbdcopy multi-connection options (sessions/pipeline/multiconn, connections/requests) via dict variables
- Skip the VMware VIX DiskLib (libdir) check on the conversion host when a custom nbdkit plugin is used
- Wait for the custom nbdkit plugin backend connection to open before starting nbdcopy
- Fix shell quoting so VM names containing spaces no longer break virt-v2v-in-place
- Look up the Cinder boot volume by UUID and treat an in-use boot volume on an active instance as success
- Wrap migrated instances in a Heat stack, with adopt/abandon support for migration rollbacks
- Retry instance creation on rollback status codes
- Discover all disk keys from disk_info for data_volume_ids
- Remove vCenter credentials from the migration log file
- Move openstack_insecure under dst_cloud, make esxi_hostname optional and add block_storage_api_version
- Add argument_specs for the prelude role and the custom plugin option
- Update sanity tests for ansible-core 2.18 and 2.19 and fix non-unique task names for ansible-lint
- Switch builds to the os-migrate CentOS builder container image

## v2.4.0

- Add migration through a proxy VM in vCenter, authenticating only against the VMware APIs
- Add setup tasks for the proxy VM and skip the libdir check when the proxy transport is enabled
- Add guest_inspect: an opt-in migration precheck built on virt-inspector, implemented as a Go module
- Enable the use of Cloudbase OpenVixDiskLib as a Python nbdkit plugin, and update its repository URL
- Add a file key and IO buffer parameters for the custom nbdkit plugin
- Remove the SCSI controller cap so more than 14 disks are supported
- Skip duplicate backing UUIDs when one is already present
- Fix the assumeZero option, which was never applied
- Fix the osm systemd service
- Fix the VM path and update the migration data report
- Add a module_args test to catch variables lost between Ansible and the Go modules
- Fix and enable pytest, and clean up the sanity test exceptions
- Fix a version mismatch and document the dependency requirements in README.md
