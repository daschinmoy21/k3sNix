// Package inventory tracks which store paths exist on this node.
// The have-set stays local. It is never uploaded anywhere.
package inventory

import (
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"k3snix/internal/closure"
)

// lockSuffix marks the lock file nix holds beside a store path it is
// writing.
const lockSuffix = ".lock"

// Store is a cached listing of a Nix store directory.
type Store struct {
	Dir string
	TTL time.Duration

	// refreshMu serializes scans. Without it two overlapping Refreshes
	// publish in lock-acquisition order, so an older ReadDir can finish
	// last and overwrite a newer listing.
	refreshMu sync.Mutex

	mu sync.Mutex
	// byHash maps each listed path's 32-char store hash to its name in Dir.
	// Names, not full paths: one string per entry, with the key sharing its
	// bytes, keeps the listing of a 20k-entry store near 3 MB.
	byHash  map[string]string
	fetched time.Time
	// mtime is Dir's modification time when the listing was taken, and
	// settled whether it was safe to trust (see refresh).
	mtime   time.Time
	settled bool
}

// New returns a Store listing dir. An empty dir defaults to /nix/store and
// an unset TTL defaults to 2s. TTL == 0 refreshes on every lookup.
func New(dir string) *Store {
	if dir == "" {
		dir = "/nix/store"
	}
	return &Store{Dir: dir, TTL: 2 * time.Second}
}

// Refresh rescans the store directory. Keys are full paths. Entries whose
// name starts with "." are skipped, and so are paths nix is still writing:
// nix holds "<path>.lock" while it builds or substitutes <path> and deletes
// it once the path is registered, so a path with a lock beside it may be
// half-written. The lock files themselves are never paths, but a read-only
// store path named "*.lock" is (see isLock). A lock left by a
// crashed nix keeps its path out of the have-set, which over-reports missing
// bytes rather than claiming bytes the node may not hold. Scans run one at a
// time.
func (s *Store) Refresh() error {
	s.refreshMu.Lock()
	defer s.refreshMu.Unlock()
	return s.refresh()
}

// isLock reports whether name in dir is a lock file nix holds rather than
// a store path whose name happens to end in ".lock", such as a fetched
// Cargo.lock. Nix creates its locks writable by their owner; a registered
// store path has been made read-only.
func isLock(dir, name string) bool {
	if !strings.HasSuffix(name, lockSuffix) {
		return false
	}
	info, err := os.Lstat(filepath.Join(dir, name))
	if err != nil {
		// Removed since the listing: nix just released it. Treat it as
		// held for this scan; the next one sees the path unlocked.
		return true
	}
	return info.Mode().IsRegular() && info.Mode().Perm()&0o200 != 0
}

func (s *Store) refresh() error {
	start := time.Now()
	fi, err := os.Stat(s.Dir)
	if err != nil {
		return err
	}
	// Adding or removing an entry, lock files included, changes Dir's
	// mtime. If it is unchanged since a listing taken more than a second
	// after it, nothing was added or removed since, even with a coarse
	// mtime, so the rescan is skipped: the readiness probe and the
	// extender would otherwise list a 20k-entry store every few seconds.
	s.mu.Lock()
	if s.byHash != nil && s.settled && fi.ModTime().Equal(s.mtime) {
		s.fetched = start
		s.mu.Unlock()
		return nil
	}
	s.mu.Unlock()

	f, err := os.Open(s.Dir)
	if err != nil {
		return err
	}
	// Names only: os.ReadDir would also sort the entries and allocate one
	// DirEntry each.
	names, err := f.Readdirnames(-1)
	f.Close()
	if err != nil {
		return err
	}
	locked := map[string]struct{}{} // lock files and the paths they lock
	for _, name := range names {
		if isLock(s.Dir, name) {
			locked[name] = struct{}{}
			locked[strings.TrimSuffix(name, lockSuffix)] = struct{}{}
		}
	}
	byHash := make(map[string]string, len(names))
	for _, name := range names {
		if len(name) < 32 || strings.HasPrefix(name, ".") {
			continue
		}
		if _, ok := locked[name]; ok {
			continue
		}
		// Two names with one hash: keep the shorter, the store path itself
		// rather than a leftover such as "<path>.chroot".
		if old, dup := byHash[name[:32]]; dup && len(old) <= len(name) {
			continue
		}
		byHash[name[:32]] = name
	}
	s.mu.Lock()
	s.byHash = byHash
	s.fetched = start
	s.mtime = fi.ModTime()
	s.settled = start.Sub(fi.ModTime()) > time.Second
	s.mu.Unlock()
	return nil
}

// stale reports whether the listing needs a rescan.
func (s *Store) stale() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.TTL == 0 || s.byHash == nil || time.Since(s.fetched) > s.TTL
}

// snapshot returns the listing, refreshing it first when stale. A failed
// refresh keeps the previous listing. Refreshes are serialized and the
// staleness is re-checked after acquiring the lock, so a caller that
// queued behind another scan does not repeat it. The map is never modified
// after it is published, so callers may read it without the lock.
func (s *Store) snapshot() map[string]string {
	if s.stale() {
		s.refreshMu.Lock()
		if s.stale() {
			_ = s.refresh()
		}
		s.refreshMu.Unlock()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.byHash
}

// has reports whether a path with base's name is listed.
func has(byHash map[string]string, base string) bool {
	return len(base) >= 32 && byHash[base[:32]] == base
}

// Missing computes missing NAR bytes for c using each path's NarSize from
// the closure. A path counts as present when its basename is listed under
// the store directory, whatever directory the closure names it under.
func (s *Store) Missing(c closure.Closure) closure.Missing {
	byHash := s.snapshot()
	mapped := make(map[string]struct{}, len(c.Paths))
	for _, p := range c.Paths {
		if has(byHash, filepath.Base(p.Path)) {
			mapped[p.Path] = struct{}{}
		}
	}
	return closure.MissingAgainst(c, mapped)
}

// LookupHash returns the full path whose 32-character store hash equals
// hash, or "" when nothing matches. Any other length never matches.
func (s *Store) LookupHash(hash string) string {
	name, ok := s.snapshot()[hash]
	if !ok {
		return ""
	}
	return filepath.Join(s.Dir, name)
}

// Count is the number of listed store paths.
func (s *Store) Count() int {
	return len(s.snapshot())
}
