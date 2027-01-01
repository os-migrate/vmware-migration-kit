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
 */

package moduleutils

import (
	"net/http"
	"testing"

	"vmware-migration-kit/plugins/module_utils/openstack"

	"github.com/gophercloud/gophercloud/v2/testhelper"
	"github.com/gophercloud/gophercloud/v2/testhelper/client"
)

func TestWaitForPortDeletedIgnoresOnlyNotFound(t *testing.T) {
	for _, tc := range []struct {
		code    int
		wantErr bool
	}{
		{http.StatusNotFound, false},
		{http.StatusInternalServerError, true},
	} {
		testhelper.SetupHTTP()
		testhelper.Mux.HandleFunc("/ports/port-1", func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(tc.code)
		})

		err := openstack.WaitForPortStatus(client.ServiceClient(), "port-1", "deleted", 1)
		if (err != nil) != tc.wantErr {
			t.Errorf("HTTP %d: got error %v, want error %v", tc.code, err, tc.wantErr)
		}
		testhelper.TeardownHTTP()
	}
}
