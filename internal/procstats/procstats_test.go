package procstats

import (
	"bytes"
	"runtime"
	"strconv"
	"strings"
	"testing"
)

func TestWrite(t *testing.T) {
	var buf bytes.Buffer
	Write(&buf, "k3snix")
	got := map[string]uint64{}
	for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
		f := strings.Fields(line)
		if len(f) != 2 {
			t.Fatalf("bad line %q", line)
		}
		v, err := strconv.ParseUint(f[1], 10, 64)
		if err != nil {
			t.Fatalf("line %q: %v", line, err)
		}
		got[f[0]] = v
	}
	for _, name := range []string{"k3snix_go_goroutines", "k3snix_go_heap_inuse_bytes"} {
		if got[name] == 0 {
			t.Errorf("%s missing or zero in:\n%s", name, buf.String())
		}
	}
	if runtime.GOOS == "linux" {
		for _, name := range []string{"k3snix_process_open_fds", "k3snix_process_resident_bytes"} {
			if got[name] == 0 {
				t.Errorf("%s missing or zero on linux in:\n%s", name, buf.String())
			}
		}
	}
}
