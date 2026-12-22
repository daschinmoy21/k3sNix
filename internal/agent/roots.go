package agent

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"k3snix/internal/closure"
)

// Pod GC roots. After /v1/fetch materializes a closure for a pod, the agent
// records a root for the pod: a symlink named by the pod UID, in RootsDir,
// pointing at the closure's root store path. With the nix materializer
// RootsDir lives under /nix/var/nix/gcroots, so nix-collect-garbage keeps
// every path a running pod needs. With the dir materializer, /v1/gc applies
// the same rule to the agent's own store. Roots of pods that no longer
// exist on the node are removed by Reconcile.

// podUID matches a Kubernetes UID: hex digits and dashes.
var podUID = regexp.MustCompile(`^[0-9a-f-]{1,64}$`)

// errRootConflict: the pod already roots another closure. Moving the root
// would leave the first closure unprotected while the pod runs (#97).
var errRootConflict = errors.New("pod already roots another closure")

// addRoot points RootsDir/uid at the closure's root path, atomically. The
// link names the path under the host's store directory, since Nix on the
// host is what reads the roots. A pod roots one closure: the same one again
// is a no-op, another is errRootConflict.
func (s *Server) addRoot(uid string, c closure.Closure) error {
	if s.RootsDir == "" {
		return errors.New("pod roots are disabled (no -gcroots-dir)")
	}
	if !podUID.MatchString(uid) {
		return fmt.Errorf("bad pod uid %q", uid)
	}
	if c.Root == "" {
		return errors.New("closure has no root path")
	}
	if !s.present(closure.Path{Path: c.Root}) {
		return fmt.Errorf("closure root %s is not in the store", filepath.Base(c.Root))
	}
	if err := os.MkdirAll(s.RootsDir, 0o755); err != nil {
		return err
	}
	target := filepath.Join(s.nixStoreDir(), filepath.Base(c.Root))
	// One lock for the check and the rename, which also keeps two fetches
	// for one pod off the shared temp link (#97).
	s.rootMu.Lock()
	defer s.rootMu.Unlock()
	link := filepath.Join(s.RootsDir, uid)
	if old, err := os.Readlink(link); err == nil && old != target {
		return fmt.Errorf("%w: pod %s roots %s, not %s", errRootConflict, uid, filepath.Base(old), filepath.Base(target))
	}
	tmp := filepath.Join(s.RootsDir, ".tmp-"+uid)
	os.Remove(tmp)
	if err := os.Symlink(target, tmp); err != nil {
		return err
	}
	return os.Rename(tmp, link)
}

// holdPrefix names the per-fetch root directories in RootsDir. The dot
// keeps them out of roots(), which only reads pod UIDs.
const holdPrefix = ".fetch-"

// holdPaths roots every path of c for the length of one fetch: a directory
// in RootsDir with a link per path, written before any import starts.
// nix-collect-garbage reads its roots afresh on every run and skips a link
// whose target is not valid yet, so each path is kept from the moment its
// import makes it valid. A collection already running keeps an imported path
// through the import's temporary root, and a path the store already had
// through the one validHaves registers before checking it (#81). The caller
// removes the directory once the pod's root holds the closure.
func (s *Server) holdPaths(c closure.Closure) (string, error) {
	if err := os.MkdirAll(s.RootsDir, 0o755); err != nil {
		return "", err
	}
	dir, err := os.MkdirTemp(s.RootsDir, holdPrefix)
	if err != nil {
		return "", err
	}
	for _, p := range c.Paths {
		name := filepath.Base(p.Path)
		if err := os.Symlink(filepath.Join(s.nixStoreDir(), name), filepath.Join(dir, name)); err != nil {
			os.RemoveAll(dir)
			return "", err
		}
	}
	return dir, nil
}

// roots returns pod UID -> root store path for every pod root.
func (s *Server) roots() (map[string]string, error) {
	out := map[string]string{}
	if s.RootsDir == "" {
		return out, nil
	}
	ents, err := os.ReadDir(s.RootsDir)
	if errors.Is(err, os.ErrNotExist) {
		return out, nil
	}
	if err != nil {
		return nil, err
	}
	for _, e := range ents {
		if !podUID.MatchString(e.Name()) {
			continue
		}
		target, err := os.Readlink(filepath.Join(s.RootsDir, e.Name()))
		if err != nil {
			continue
		}
		out[e.Name()] = target
	}
	return out, nil
}

// Reconcile removes the root of every pod whose directory is gone from
// PodsDir, the kubelet's pod directory (/var/lib/kubelet/pods). The kubelet
// removes a pod's directory once the pod is deleted and its volumes are torn
// down, so a root outlives its pod by at most one reconcile interval. It
// returns how many roots it removed.
func (s *Server) Reconcile() (int, error) {
	if s.RootsDir == "" || s.PodsDir == "" {
		return 0, nil
	}
	if _, err := os.Stat(s.PodsDir); err != nil {
		// Without the kubelet directory every pod would look deleted.
		return 0, fmt.Errorf("pods dir: %w", err)
	}
	if s.SelfPodUID != "" {
		// A directory that exists but is not the one the kubelet uses
		// would make every pod look deleted too.
		if _, err := os.Stat(filepath.Join(s.PodsDir, s.SelfPodUID)); err != nil {
			return 0, fmt.Errorf("pods dir %s does not hold this agent's own pod %s, so it is not the kubelet's live pod directory; removing no root: %w",
				s.PodsDir, s.SelfPodUID, err)
		}
	}
	// Holds a crashed agent left behind would keep their paths forever.
	// With no fetch running, none is live.
	if s.gcMu.TryLock() {
		stale, _ := filepath.Glob(filepath.Join(s.RootsDir, holdPrefix+"*"))
		for _, dir := range stale {
			os.RemoveAll(dir)
		}
		s.gcMu.Unlock()
	}
	roots, err := s.roots()
	if err != nil {
		return 0, err
	}
	removed := 0
	for uid := range roots {
		if _, err := os.Stat(filepath.Join(s.PodsDir, uid)); !errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err := os.Remove(filepath.Join(s.RootsDir, uid)); err == nil {
			removed++
			if s.Log != nil {
				s.Log.Printf("roots: pod %s is gone, removed its root", uid)
			}
		}
	}
	return removed, nil
}

// RunReconciler calls Reconcile every interval until stop is closed. A
// failure is logged when its text changes, not on every tick.
func (s *Server) RunReconciler(interval time.Duration, stop <-chan struct{}) {
	t := time.NewTicker(interval)
	defer t.Stop()
	last := ""
	for {
		select {
		case <-stop:
			return
		case <-t.C:
			_, err := s.Reconcile()
			switch {
			case err != nil && err.Error() != last:
				s.logError("roots", s.RootsDir, err)
				last = err.Error()
			case err == nil && last != "":
				if s.Log != nil {
					s.Log.Printf("roots: reconcile ok again")
				}
				last = ""
			}
		}
	}
}

// GCResp reports a /v1/gc run.
type GCResp struct {
	Roots        int      `json:"roots"`
	LivePaths    int      `json:"live_paths"`
	Removed      []string `json:"removed"`
	RemovedBytes uint64   `json:"removed_bytes"`
}

// handleGC deletes every catalog path in the agent's own store that no pod
// root needs. Paths the catalog does not describe are never touched, and
// GC refuses to run on a nix-managed store, where nix-collect-garbage does
// the same job from the same roots. A root whose closure is not in the
// catalog keeps the whole store, because its references are unknown.
func (s *Server) handleGC(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "POST only", http.StatusMethodNotAllowed)
		return
	}
	io.Copy(io.Discard, io.LimitReader(r.Body, 4<<10))
	if _, ok := s.Materializer.(DirMaterializer); !ok {
		http.Error(w, "gc runs only on a -materialize=dir store; use nix-collect-garbage", http.StatusBadRequest)
		return
	}
	if s.Catalog == nil {
		http.Error(w, "no catalog", http.StatusBadRequest)
		return
	}
	// Without -gcroots-dir no pod can hold a root, so every catalog path
	// would look dead, including those running pods use (#92).
	if s.RootsDir == "" {
		http.Error(w, "gc needs -gcroots-dir: without pod roots every catalog path looks unused", http.StatusBadRequest)
		return
	}
	// No fetch runs while the live set is computed and paths are removed.
	// TryLock, not Lock: a waiting Lock would block every new fetch until
	// the running ones finish (#94), so a GC during a fetch is refused.
	if !s.gcMu.TryLock() {
		w.Header().Set("Retry-After", "5")
		http.Error(w, "a fetch is running; retry the gc", http.StatusServiceUnavailable)
		return
	}
	defer s.gcMu.Unlock()
	roots, err := s.roots()
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	live := map[string]bool{}
	for uid, target := range roots {
		c, ok := s.Catalog.ByRoot(filepath.Join("/nix/store", filepath.Base(target)))
		if !ok {
			http.Error(w, fmt.Sprintf("root of pod %s (%s) is not a catalog closure; not collecting", uid, target),
				http.StatusConflict)
			return
		}
		for _, p := range c.Paths {
			live[filepath.Base(p.Path)] = true
		}
	}
	resp := GCResp{Roots: len(roots), LivePaths: len(live), Removed: []string{}}
	ents, err := os.ReadDir(s.Store.Dir)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	for _, e := range ents {
		name := e.Name()
		meta, inCatalog := s.catalogPaths[name]
		if !inCatalog || live[name] || strings.HasPrefix(name, ".") {
			continue
		}
		removeTree(filepath.Join(s.Store.Dir, name))
		resp.Removed = append(resp.Removed, meta.Path)
		resp.RemovedBytes += meta.NarSize
	}
	sort.Strings(resp.Removed)
	s.Store.Refresh()
	s.mu.Lock()
	s.gcRuns++
	s.gcRemovedBytes += int64(resp.RemovedBytes)
	s.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}
