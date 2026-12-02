package inventory

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"k3snix/internal/closure"
)

func testClosure() closure.Closure {
	return closure.Closure{Paths: []closure.Path{
		{Path: "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a", NarSize: 10},
		{Path: "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b", NarSize: 20},
		{Path: "/nix/store/cccccccccccccccccccccccccccccccc-c", NarSize: 40},
	}}
}

func seed(t *testing.T, dir string, basenames []string) {
	t.Helper()
	for _, name := range basenames {
		// The on-disk size (5 bytes) differs from the closure NarSize on
		// purpose: Missing must use the closure sizes.
		if err := os.WriteFile(filepath.Join(dir, name), []byte("12345"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

func TestMissingWarmPartialCold(t *testing.T) {
	c := testClosure()
	basenames := []string{
		"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a",
		"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b",
		"cccccccccccccccccccccccccccccccc-c",
	}

	for _, tc := range []struct {
		name         string
		present      []string
		missingBytes uint64
		haveBytes    uint64
		havePaths    int
		missingPaths int
	}{
		{"warm", basenames, 0, 70, 3, 0},
		{"partial", basenames[:2], 40, 30, 2, 1},
		{"cold", nil, 70, 0, 0, 3},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			seed(t, dir, tc.present)
			s := New(dir)
			s.TTL = 0
			m := s.Missing(c)
			if m.MissingBytes != tc.missingBytes || m.HaveBytes != tc.haveBytes ||
				m.TotalBytes != 70 || m.HavePaths != tc.havePaths ||
				m.TotalPaths != 3 || len(m.MissingPaths) != tc.missingPaths {
				t.Fatalf("%+v", m)
			}
		})
	}
}

func TestMissingBasenameAlias(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	s := New(dir)
	s.TTL = 0
	c := testClosure()
	m := s.Missing(c)
	if m.HaveBytes != 10 || m.MissingBytes != 60 {
		t.Fatalf("%+v", m)
	}
	if m.MissingPaths[0] != "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b" {
		t.Fatalf("missing paths %v", m.MissingPaths)
	}
}

func TestTTLHidesNewFile(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	s := New(dir)
	s.TTL = time.Hour
	if err := s.Refresh(); err != nil {
		t.Fatal(err)
	}

	seed(t, dir, []string{"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b"})
	m := s.Missing(testClosure())
	if m.HavePaths != 1 {
		t.Fatalf("new file must stay hidden until Refresh: %+v", m)
	}
	if got := s.LookupHash("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"); got != "" {
		t.Fatalf("LookupHash saw hidden file %q", got)
	}

	if err := s.Refresh(); err != nil {
		t.Fatal(err)
	}
	m = s.Missing(testClosure())
	if m.HavePaths != 2 {
		t.Fatalf("Refresh must expose the new file: %+v", m)
	}
	if got := s.LookupHash("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"); filepath.Base(got) != "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b" {
		t.Fatalf("LookupHash got %q", got)
	}
}

func TestTTLZeroRefreshesEveryLookup(t *testing.T) {
	dir := t.TempDir()
	s := New(dir)
	s.TTL = 0
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	m := s.Missing(testClosure())
	if m.HavePaths != 1 {
		t.Fatalf("TTL 0 must see the file without an explicit Refresh: %+v", m)
	}
}

func TestLookupHash(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{"cccccccccccccccccccccccccccccccc-pkg"})
	s := New(dir)
	s.TTL = 0
	if got := s.LookupHash("cccccccccccccccccccccccccccccccc"); filepath.Base(got) != "cccccccccccccccccccccccccccccccc-pkg" {
		t.Fatalf("got %q", got)
	}
	if got := s.LookupHash("dddddddddddddddddddddddddddddddd"); got != "" {
		t.Fatalf("expected empty, got %q", got)
	}
}

func TestSkipsDotFiles(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	if err := os.WriteFile(filepath.Join(dir, ".hidden"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	s := New(dir)
	s.TTL = 0
	if got := s.Count(); got != 1 {
		t.Fatalf("count = %d, want 1", got)
	}
}

func TestDefaultDir(t *testing.T) {
	if got := New("").Dir; got != "/nix/store" {
		t.Fatalf("default dir = %q", got)
	}
	if got := New("").TTL; got != 2*time.Second {
		t.Fatalf("default ttl = %v", got)
	}
}

func TestSkipsPathsNixIsWriting(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{
		"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a",
		"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b",
		"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b.lock", // b is still being written
		"dddddddddddddddddddddddddddddddd-d.lock", // lock before the path appears
	})
	s := New(dir)
	s.TTL = 0

	m := s.Missing(testClosure())
	if m.HavePaths != 1 || m.MissingBytes != 60 {
		t.Fatalf("have %d paths, missing %d bytes; want 1 path, 60 bytes (b and c missing)", m.HavePaths, m.MissingBytes)
	}
	if got := s.Count(); got != 1 {
		t.Fatalf("count = %d, want 1: lock files and locked paths are not store paths", got)
	}
	if got := s.LookupHash("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"); got != "" {
		t.Fatalf("LookupHash served a locked path: %q", got)
	}

	// Once nix registers b and drops the lock, b counts.
	if err := os.Remove(filepath.Join(dir, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b.lock")); err != nil {
		t.Fatal(err)
	}
	if m := s.Missing(testClosure()); m.HavePaths != 2 || m.MissingBytes != 40 {
		t.Fatalf("after unlock: have %d paths, missing %d bytes; want 2, 40", m.HavePaths, m.MissingBytes)
	}
}

func TestReadOnlyLockNamedPathIsAPath(t *testing.T) {
	// A fetched Cargo.lock is a store path whose name ends in ".lock". Nix
	// leaves it read-only, unlike the writable lock files it holds.
	dir := t.TempDir()
	const name = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-Cargo.lock"
	if err := os.WriteFile(filepath.Join(dir, name), []byte("12345"), 0o444); err != nil {
		t.Fatal(err)
	}
	s := New(dir)
	s.TTL = 0

	if got := s.Count(); got != 1 {
		t.Fatalf("count = %d, want 1: a read-only *.lock is a store path", got)
	}
	if got, want := s.LookupHash("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"), filepath.Join(dir, name); got != want {
		t.Fatalf("LookupHash = %q, want %q", got, want)
	}
}

func TestUnchangedStoreIsNotRescanned(t *testing.T) {
	dir := t.TempDir()
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	old := time.Now().Add(-time.Hour)
	if err := os.Chtimes(dir, old, old); err != nil {
		t.Fatal(err)
	}
	s := New(dir)
	s.TTL = 0
	if got := s.Count(); got != 1 {
		t.Fatalf("count = %d, want 1", got)
	}

	// An entry whose arrival left the directory's mtime as it was is not
	// seen: the listing was skipped, not repeated.
	seed(t, dir, []string{"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b"})
	if err := os.Chtimes(dir, old, old); err != nil {
		t.Fatal(err)
	}
	if got := s.Count(); got != 1 {
		t.Fatalf("count = %d, want 1: an unchanged mtime must skip the rescan", got)
	}

	// Any real change moves the mtime, and the next lookup rescans.
	seed(t, dir, []string{"cccccccccccccccccccccccccccccccc-c"})
	if got := s.Count(); got != 3 {
		t.Fatalf("count = %d, want 3 after the mtime changed", got)
	}
}

func TestFreshMtimeIsNotTrusted(t *testing.T) {
	// A listing taken within a second of the last change may have raced
	// it, so an equal mtime must not skip the next scan.
	dir := t.TempDir()
	seed(t, dir, []string{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"})
	now := time.Now()
	if err := os.Chtimes(dir, now, now); err != nil {
		t.Fatal(err)
	}
	s := New(dir)
	s.TTL = 0
	s.Count()
	seed(t, dir, []string{"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b"})
	if err := os.Chtimes(dir, now, now); err != nil {
		t.Fatal(err)
	}
	if got := s.Count(); got != 2 {
		t.Fatalf("count = %d, want 2: a fresh mtime must not skip the rescan", got)
	}
}

func TestSharedHashKeepsTheStorePath(t *testing.T) {
	// A leftover such as "<path>.chroot" shares its path's hash. The store
	// path itself, the shorter name, must win whatever order the names are
	// listed in.
	dir := t.TempDir()
	seed(t, dir, []string{
		"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a.chroot",
		"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a",
	})
	s := New(dir)
	s.TTL = 0
	if m := s.Missing(testClosure()); m.HavePaths != 1 || m.MissingBytes != 60 {
		t.Fatalf("have %d paths, missing %d bytes; want a present, 60 bytes missing", m.HavePaths, m.MissingBytes)
	}
	if got, want := s.LookupHash("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"), filepath.Join(dir, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a"); got != want {
		t.Fatalf("LookupHash = %q, want %q", got, want)
	}
}
