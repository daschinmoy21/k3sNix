package agent

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"k3snix/internal/closure"
	"k3snix/internal/nar"
	"k3snix/internal/nixbase32"
)

const (
	uidA = "0f3e2c1a-aaaa-4bbb-8ccc-000000000001"
	uidB = "0f3e2c1a-aaaa-4bbb-8ccc-000000000002"
)

// addTool adds a second catalog closure, tool, that shares libc with app.
func (f fetchFixture) addTool(t *testing.T) string {
	t.Helper()
	const toolName = "dddddddddddddddddddddddddddddddd-tool"
	mustDir(t, filepath.Join(f.origin, toolName))
	mustFile(t, filepath.Join(f.origin, toolName, "tool"), []byte("tool"))
	tool := pathEntry(t, f.origin, toolName, toolName, fLibcName)
	doc, err := json.Marshal(map[string]any{
		"label": "tool", "root": tool.Path,
		"paths": []any{tool, f.paths[fLibcName]},
	})
	if err != nil {
		t.Fatal(err)
	}
	mustFile(t, filepath.Join(f.catDir, "tool.json"), doc)
	return toolName
}

func postGC(t *testing.T, url string) (int, GCResp, string) {
	t.Helper()
	resp, err := http.Post(url+"/v1/gc", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var out GCResp
	if resp.StatusCode == http.StatusOK {
		if err := json.Unmarshal(raw, &out); err != nil {
			t.Fatal(err)
		}
	}
	return resp.StatusCode, out, string(raw)
}

func TestPodRootsKeepSharedPaths(t *testing.T) {
	f := newFetchFixture(t)
	toolName := f.addTool(t)
	_, origin := f.serve(t, f.origin, nil)

	dir := t.TempDir()
	roots := t.TempDir()
	pods := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	n.RootsDir = roots
	n.PodsDir = pods
	for _, uid := range []string{uidA, uidB} {
		mustDir(t, filepath.Join(pods, uid))
	}

	if code, _, raw := postFetch(t, srv.URL, `{"label":"app","pod_uid":"`+uidA+`"}`); code != 200 {
		t.Fatalf("fetch app: %d %s", code, raw)
	}
	if code, _, raw := postFetch(t, srv.URL, `{"label":"tool","pod_uid":"`+uidB+`"}`); code != 200 {
		t.Fatalf("fetch tool: %d %s", code, raw)
	}
	target, err := os.Readlink(filepath.Join(roots, uidA))
	if err != nil || target != filepath.Join(dir, fAppName) {
		t.Fatalf("root for pod A -> %q (%v), want the app path", target, err)
	}

	// Both pods run: nothing is collectable.
	code, gc, raw := postGC(t, srv.URL)
	if code != 200 || len(gc.Removed) != 0 || gc.Roots != 2 {
		t.Fatalf("gc with both pods: %d %+v %s", code, gc, raw)
	}

	// Pod A goes away. Its root goes with it; tool's libc stays.
	os.Remove(filepath.Join(pods, uidA))
	if removed, err := n.Reconcile(); err != nil || removed != 1 {
		t.Fatalf("Reconcile = %d, %v; want 1 root removed", removed, err)
	}
	code, gc, raw = postGC(t, srv.URL)
	if code != 200 {
		t.Fatalf("gc: %d %s", code, raw)
	}
	want := []string{"/nix/store/" + fAppName, "/nix/store/" + fLibName}
	if strings.Join(gc.Removed, ",") != strings.Join(want, ",") {
		t.Fatalf("gc removed %v, want %v", gc.Removed, want)
	}
	for _, name := range []string{toolName, fLibcName} {
		if _, err := os.Stat(filepath.Join(dir, name)); err != nil {
			t.Fatalf("%s removed although pod B needs it: %v", name, err)
		}
	}
	for _, name := range []string{fAppName, fLibName} {
		if _, err := os.Lstat(filepath.Join(dir, name)); err == nil {
			t.Fatalf("%s survived gc without a root", name)
		}
	}
}

func TestReconcileNeedsPodsDir(t *testing.T) {
	n := newServer(t, t.TempDir())
	n.RootsDir = t.TempDir()
	n.PodsDir = filepath.Join(t.TempDir(), "missing")
	if err := os.Symlink("/nix/store/x", filepath.Join(n.RootsDir, uidA)); err != nil {
		t.Fatal(err)
	}
	// Without the kubelet's directory every pod would look deleted, so
	// nothing is removed.
	if removed, err := n.Reconcile(); err == nil || removed != 0 {
		t.Fatalf("Reconcile = %d, %v; want an error and no removal", removed, err)
	}
	if _, err := os.Lstat(filepath.Join(n.RootsDir, uidA)); err != nil {
		t.Fatal("root removed")
	}
}

// #99: a pods dir that exists but is not the kubelet's live one (it lacks
// the agent's own pod) must not make every pod look deleted.
func TestReconcileNeedsItsOwnPodInPodsDir(t *testing.T) {
	n := newServer(t, t.TempDir())
	n.RootsDir = t.TempDir()
	n.PodsDir = t.TempDir()
	n.SelfPodUID = uidB
	if err := os.Symlink("/nix/store/x", filepath.Join(n.RootsDir, uidA)); err != nil {
		t.Fatal(err)
	}
	if removed, err := n.Reconcile(); err == nil || removed != 0 {
		t.Fatalf("Reconcile = %d, %v; want an error and no removal", removed, err)
	}
	if _, err := os.Lstat(filepath.Join(n.RootsDir, uidA)); err != nil {
		t.Fatal("root removed while the pods dir was not the live one")
	}
	// The agent's own pod is there: the dir is live, and pod A is gone.
	mustDir(t, filepath.Join(n.PodsDir, uidB))
	if removed, err := n.Reconcile(); err != nil || removed != 1 {
		t.Fatalf("Reconcile = %d, %v; want pod A's root removed", removed, err)
	}
}

func TestRunReconcilerLogsAFailureOnce(t *testing.T) {
	n := newServer(t, t.TempDir())
	n.RootsDir = t.TempDir()
	n.PodsDir = t.TempDir()
	n.SelfPodUID = uidB
	var buf bytes.Buffer
	n.Log = log.New(&buf, "", 0)
	stop, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		n.RunReconciler(time.Millisecond, stop)
	}()
	time.Sleep(50 * time.Millisecond)
	close(stop)
	<-done
	if got := strings.Count(buf.String(), "removing no root"); got != 1 {
		t.Fatalf("failure logged %d times, want once: %q", got, buf.String())
	}
}

func TestFetchRejectsBadPodUID(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serve(t, f.origin, nil)
	n, srv := f.serve(t, t.TempDir(), nil)
	n.Origin = origin.URL
	n.RootsDir = t.TempDir()
	code, _, raw := postFetch(t, srv.URL, `{"label":"app","pod_uid":"../../etc"}`)
	if code != http.StatusBadRequest {
		t.Fatalf("status %d, want 400: %s", code, raw)
	}
}

// pathEntry describes store/name with its real NAR hash and size.
func pathEntry(t *testing.T, store, name string, refs ...string) closure.Path {
	t.Helper()
	var buf bytes.Buffer
	if err := nar.Write(&buf, filepath.Join(store, name)); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(buf.Bytes())
	p := closure.Path{
		Path:    "/nix/store/" + name,
		NarSize: uint64(buf.Len()),
		NarHash: "sha256:" + nixbase32.EncodeToString(sum[:]),
	}
	for _, r := range refs {
		p.References = append(p.References, "/nix/store/"+r)
	}
	return p
}

// holdChecker records, at every import, which paths the per-fetch hold
// roots.
type holdChecker struct {
	Materializer
	roots string
	mu    *sync.Mutex
	held  map[string][]string // path imported -> basenames held at the time
}

func (h holdChecker) Materialize(p closure.Path, f *os.File, cl map[string]closure.Path) error {
	links, _ := filepath.Glob(filepath.Join(h.roots, holdPrefix+"*", "*"))
	var names []string
	for _, l := range links {
		names = append(names, filepath.Base(l))
	}
	h.mu.Lock()
	h.held[filepath.Base(p.Path)] = names
	h.mu.Unlock()
	return h.Materializer.Materialize(p, f, cl)
}

func TestFetchHoldsEveryPathUntilThePodRoot(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serve(t, f.origin, nil)
	dir, roots, pods := t.TempDir(), t.TempDir(), t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	n.RootsDir = roots
	n.PodsDir = pods
	h := holdChecker{Materializer: n.Materializer, roots: roots, mu: &sync.Mutex{}, held: map[string][]string{}}
	n.Materializer = h

	if code, _, raw := postFetch(t, srv.URL, `{"label":"app","pod_uid":"`+uidA+`"}`); code != 200 {
		t.Fatalf("fetch: %d %s", code, raw)
	}
	// Every import, the first included, ran with all three paths rooted,
	// so a collection between two imports keeps what the first installed.
	want := strings.Join([]string{fAppName, fLibName, fLibcName}, ",")
	if len(h.held) != 3 {
		t.Fatalf("imported %d paths, want 3", len(h.held))
	}
	for path, names := range h.held {
		if got := strings.Join(names, ","); got != want {
			t.Fatalf("importing %s, held %q; want %q", path, got, want)
		}
	}
	if stale, _ := filepath.Glob(filepath.Join(roots, holdPrefix+"*")); len(stale) != 0 {
		t.Fatalf("hold left behind: %v", stale)
	}
	if _, err := os.Readlink(filepath.Join(roots, uidA)); err != nil {
		t.Fatalf("pod root missing: %v", err)
	}
}

func TestReconcileDropsHoldsOnlyWhenNoFetchRuns(t *testing.T) {
	n := newServer(t, t.TempDir())
	n.RootsDir = t.TempDir()
	n.PodsDir = t.TempDir()
	hold, err := n.holdPaths(closure.Closure{Paths: []closure.Path{{Path: "/nix/store/" + fLibName}}})
	if err != nil {
		t.Fatal(err)
	}

	n.gcMu.RLock() // a fetch is running
	if _, err := n.Reconcile(); err != nil {
		t.Fatal(err)
	}
	n.gcMu.RUnlock()
	if _, err := os.Stat(hold); err != nil {
		t.Fatalf("hold of a running fetch removed: %v", err)
	}

	// Nothing runs: the hold is a crashed agent's leftover.
	if _, err := n.Reconcile(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(hold); !os.IsNotExist(err) {
		t.Fatalf("stale hold kept: %v", err)
	}
}

// #97: a pod roots one closure. A second closure for the same pod is
// refused and the first stays rooted; the same closure again succeeds.
func TestSecondClosureForAPodIsRefused(t *testing.T) {
	f := newFetchFixture(t)
	f.addTool(t)
	_, origin := f.serve(t, f.origin, nil)
	dir, roots := t.TempDir(), t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	n.RootsDir = roots
	if code, _, raw := postFetch(t, srv.URL, `{"label":"app","pod_uid":"`+uidA+`"}`); code != 200 {
		t.Fatalf("fetch app: %d %s", code, raw)
	}
	if code, _, raw := postFetch(t, srv.URL, `{"label":"tool","pod_uid":"`+uidA+`"}`); code != http.StatusConflict {
		t.Fatalf("fetch tool for the same pod: %d %s, want 409", code, raw)
	}
	if target, err := os.Readlink(filepath.Join(roots, uidA)); err != nil || target != filepath.Join(dir, fAppName) {
		t.Fatalf("root for pod A -> %q (%v), want the app path still", target, err)
	}
	if code, _, raw := postFetch(t, srv.URL, `{"label":"app","pod_uid":"`+uidA+`"}`); code != 200 {
		t.Fatalf("fetch app again: %d %s", code, raw)
	}
}

// #97: concurrent addRoot calls for one pod share no temp link, so none
// loses its link to another between Symlink and Rename.
func TestConcurrentAddRootForOnePod(t *testing.T) {
	dir := t.TempDir()
	mustDir(t, filepath.Join(dir, fAppName))
	n := newServer(t, dir)
	n.RootsDir = t.TempDir()
	c := closure.Closure{Root: "/nix/store/" + fAppName}
	errs := make(chan error, 64)
	var wg sync.WaitGroup
	for range 64 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			errs <- n.addRoot(uidA, c)
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatalf("addRoot: %v", err)
		}
	}
}

func TestAddRootRefusesAMissingRoot(t *testing.T) {
	n := newServer(t, t.TempDir())
	n.RootsDir = t.TempDir()
	err := n.addRoot(uidA, closure.Closure{Root: "/nix/store/" + fAppName})
	if err == nil || !strings.Contains(err.Error(), "not in the store") {
		t.Fatalf("addRoot = %v, want a refusal", err)
	}
	if _, err := os.Lstat(filepath.Join(n.RootsDir, uidA)); err == nil {
		t.Fatal("root written for a path the store lacks")
	}
}

// #94: a GC that arrives during a fetch is refused at once instead of
// queueing behind it, so it never holds up the fetches that come after it.
func TestGCDuringAFetchIsRefusedAtOnce(t *testing.T) {
	f := newFetchFixture(t)
	n, srv := f.serve(t, t.TempDir(), nil)
	n.RootsDir = t.TempDir()
	n.PodsDir = t.TempDir()

	n.gcMu.RLock() // a fetch is running
	fetching := true
	// Released on failure too, or closing the server would wait forever
	// on a GC handler blocked behind this lock.
	t.Cleanup(func() {
		if fetching {
			n.gcMu.RUnlock()
		}
	})
	start := time.Now()
	// Bounded: a GC that waits for the fetch would hang here.
	client := &http.Client{Timeout: 2 * time.Second}
	resp, err := client.Post(srv.URL+"/v1/gc", "application/json", nil)
	if err != nil {
		t.Fatalf("gc during a fetch did not answer: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable || resp.Header.Get("Retry-After") == "" {
		t.Fatalf("gc during a fetch: %d, Retry-After %q; want 503 with Retry-After", resp.StatusCode, resp.Header.Get("Retry-After"))
	}
	if took := time.Since(start); took > time.Second {
		t.Fatalf("gc waited %v for the fetch", took)
	}
	// Nothing is left waiting: another fetch takes the lock at once.
	if !n.gcMu.TryRLock() {
		t.Fatal("a new fetch is blocked after the refused gc")
	}
	n.gcMu.RUnlock()
	n.gcMu.RUnlock()
	fetching = false

	if code, _, raw := postGC(t, srv.URL); code != http.StatusOK {
		t.Fatalf("gc with no fetch running: %d %s", code, raw)
	}
}
