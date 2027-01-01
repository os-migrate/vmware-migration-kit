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
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vmware-migration-kit/plugins/module_utils/logger"
	"vmware-migration-kit/plugins/module_utils/nbdkit"
)

// slowWriter makes the log readers lag behind the child process.
type slowWriter struct{ buf bytes.Buffer }

func (w *slowWriter) Write(p []byte) (int, error) {
	time.Sleep(time.Millisecond)
	return w.buf.Write(p)
}

func TestNbdCopyLogsAllOutputOfFailedCommand(t *testing.T) {
	// bash sources BASH_ENV before "bash -c", so this stands in for nbdcopy,
	// which is called by absolute path.
	env := filepath.Join(t.TempDir(), "fake-nbdcopy.sh")
	script := "for i in $(seq 1 200); do echo line $i >&2; done\necho LAST-ERROR >&2\nexit 1\n"
	if err := os.WriteFile(env, []byte(script), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("BASH_ENV", env)

	out := &slowWriter{}
	orig := logger.Log.Out
	logger.Log.SetOutput(out)
	defer logger.Log.SetOutput(orig)

	if err := nbdkit.NbdCopy("nbd.sock", "/dev/null", false, nil); err == nil {
		t.Fatal("expected an error")
	}
	logger.Log.SetOutput(orig) // waits for any in-flight write
	if !strings.Contains(out.buf.String(), "LAST-ERROR") {
		t.Errorf("last stderr line was not logged")
	}
}
