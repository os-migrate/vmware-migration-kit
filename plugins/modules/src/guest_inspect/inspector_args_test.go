package main

import (
	"reflect"
	"strings"
	"testing"
)

// The argv is the whole contract with the two inspectors, and getting it wrong
// is a failure that only shows up on a conversion host with a real VM
// attached. Pin it here instead.
func TestBuildInspectorArgs(t *testing.T) {
	uris := []string{
		"nbd+unix:///?socket=/tmp/a.sock",
		"nbd+unix:///?socket=/tmp/b.sock",
	}

	cases := []struct {
		name           string
		tool           string
		uris           []string
		noApplications bool
		debug          bool
		v2vRoot        string
		want           []string
	}{
		{
			name: "virt-inspector passes one -a per disk",
			tool: inspectorVirtInspector,
			uris: uris,
			want: []string{
				"--format=raw",
				"-a", "nbd+unix:///?socket=/tmp/a.sock",
				"-a", "nbd+unix:///?socket=/tmp/b.sock",
			},
		},
		{
			name:           "virt-inspector honours no_applications",
			tool:           inspectorVirtInspector,
			uris:           uris[:1],
			noApplications: true,
			want: []string{
				"--format=raw", "--no-applications",
				"-a", "nbd+unix:///?socket=/tmp/a.sock",
			},
		},
		{
			name:  "virt-inspector debug adds -v -x before the disks",
			tool:  inspectorVirtInspector,
			uris:  uris[:1],
			debug: true,
			want: []string{
				"--format=raw", "-v", "-x",
				"-a", "nbd+unix:///?socket=/tmp/a.sock",
			},
		},
		{
			// An empty inspector means the caller left it unset. Defaulting to
			// virt-inspector keeps every existing playbook working.
			name: "empty tool falls back to virt-inspector",
			tool: "",
			uris: uris[:1],
			want: []string{
				"--format=raw",
				"-a", "nbd+unix:///?socket=/tmp/a.sock",
			},
		},
		{
			name: "v2v takes the disks positionally with an explicit root",
			tool: inspectorV2vInspector,
			uris: uris,
			want: []string{
				"-i", "disk", "-if", "raw", "--root", "first",
				"nbd+unix:///?socket=/tmp/a.sock",
				"nbd+unix:///?socket=/tmp/b.sock",
				"-O", "-",
			},
		},
		{
			name:    "v2v root is overridable",
			tool:    inspectorV2vInspector,
			uris:    uris[:1],
			v2vRoot: "/dev/sda2",
			want: []string{
				"-i", "disk", "-if", "raw", "--root", "/dev/sda2",
				"nbd+unix:///?socket=/tmp/a.sock",
				"-O", "-",
			},
		},
		{
			// virt-v2v-inspector has no such flag, so passing it through would
			// make the tool exit on an unknown option.
			name:           "v2v ignores no_applications rather than forwarding it",
			tool:           inspectorV2vInspector,
			uris:           uris[:1],
			noApplications: true,
			want: []string{
				"-i", "disk", "-if", "raw", "--root", "first",
				"nbd+unix:///?socket=/tmp/a.sock",
				"-O", "-",
			},
		},
		{
			name:  "v2v debug adds -v -x before the disks",
			tool:  inspectorV2vInspector,
			uris:  uris[:1],
			debug: true,
			want: []string{
				"-i", "disk", "-if", "raw", "--root", "first", "-v", "-x",
				"nbd+unix:///?socket=/tmp/a.sock",
				"-O", "-",
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := buildInspectorArgs(tc.tool, tc.uris, tc.noApplications, tc.debug, tc.v2vRoot)
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("buildInspectorArgs(%q) =\n  %v\nwant\n  %v", tc.tool, got, tc.want)
			}
		})
	}
}

// virt-v2v's -i disk reads each disk as a positional argument. If an option
// were ever appended after them it would be parsed as another disk, so keep
// the only trailing pair the one we mean.
func TestV2vDisksComeBeforeTheOutputFlag(t *testing.T) {
	args := buildInspectorArgs(inspectorV2vInspector,
		[]string{"nbd+unix:///?socket=/tmp/a.sock"}, false, true, "")

	last := strings.Join(args[len(args)-3:], " ")
	want := "nbd+unix:///?socket=/tmp/a.sock -O -"
	if last != want {
		t.Errorf("argv tail = %q, want %q", last, want)
	}
}
