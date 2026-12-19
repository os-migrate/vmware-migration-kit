package main

import "testing"

func TestVmdkRelativePath(t *testing.T) {
	cases := []struct {
		name, in, want string
		wantErr        bool
	}{
		{"datastore path", "[ds1] vm/disk-0.vmdk", "vm/disk-0.vmdk", false},
		{"extra spaces", "[ds1]   vm/disk.vmdk ", "vm/disk.vmdk", false},
		{"no separator", "[ds1]vm/disk.vmdk", "", true},
		{"empty", "", "", true},
		{"datastore only", "[ds1] ", "", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := vmdkRelativePath(tc.in)
			if (err != nil) != tc.wantErr {
				t.Fatalf("vmdkRelativePath(%q) err = %v, wantErr %v", tc.in, err, tc.wantErr)
			}
			if got != tc.want {
				t.Errorf("vmdkRelativePath(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}
