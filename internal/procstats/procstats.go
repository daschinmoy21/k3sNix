// Package procstats writes the process's own resource gauges in the
// Prometheus text format, so CI can spot leaks and growth in the agent and
// extender without a node exporter.
package procstats

import (
	"fmt"
	"io"
	"os"
	"runtime"
	"strconv"
	"strings"
)

// Write appends <prefix>_go_goroutines, <prefix>_go_heap_inuse_bytes,
// <prefix>_process_open_fds and <prefix>_process_resident_bytes to w. The
// last two read /proc/self and are left out where it does not exist.
func Write(w io.Writer, prefix string) {
	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)
	fmt.Fprintf(w, "%s_go_goroutines %d\n", prefix, runtime.NumGoroutine())
	fmt.Fprintf(w, "%s_go_heap_inuse_bytes %d\n", prefix, ms.HeapInuse)
	if fds, err := os.ReadDir("/proc/self/fd"); err == nil {
		fmt.Fprintf(w, "%s_process_open_fds %d\n", prefix, len(fds))
	}
	if rss, ok := residentBytes(); ok {
		fmt.Fprintf(w, "%s_process_resident_bytes %d\n", prefix, rss)
	}
}

// residentBytes reads the resident set size from /proc/self/statm.
func residentBytes() (uint64, bool) {
	data, err := os.ReadFile("/proc/self/statm")
	if err != nil {
		return 0, false
	}
	fields := strings.Fields(string(data))
	if len(fields) < 2 {
		return 0, false
	}
	pages, err := strconv.ParseUint(fields[1], 10, 64)
	if err != nil {
		return 0, false
	}
	return pages * uint64(os.Getpagesize()), true
}
