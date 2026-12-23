// Package agent implements the node DaemonSet: a missing-bytes API plus a
// Nix binary cache served from the local store.
package agent

import (
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"k3snix/internal/closure"
	"k3snix/internal/inventory"
	"k3snix/internal/nar"
	"k3snix/internal/nixbase32"
	"k3snix/internal/procstats"
)

// DumpFunc writes the NAR serialization of storePath to w.
type DumpFunc func(storePath string, w io.Writer) error

// Server serves missing-byte counts and NARs for the local store.
type Server struct {
	Store    *inventory.Store
	Catalog  *closure.Catalog
	Log      *log.Logger
	DumpFunc DumpFunc

	// DumpTTL bounds how long an idle finished dump is reused. Expired
	// entries and their temp files are evicted on the next dump request or
	// release. Zero means defaultDumpTTL.
	DumpTTL time.Duration

	// MaxDumpBytes caps the total size of cached dump files. Once a dump
	// pushes the total over it, idle entries are evicted least recently
	// used first. Entries a caller still holds are never evicted, so the
	// total can exceed the cap while they are in use. Zero means
	// defaultMaxDumpBytes.
	//
	// A single dump larger than the cap is dropped as soon as its last
	// caller releases it. For a path the catalog has no narHash for, the
	// narinfo request and the NAR request that follows each dump it, so
	// such a path is dumped twice per fetch. This is accepted: Nix asks for
	// every narinfo in a closure before any NAR, so keeping large dumps
	// around until the NAR request would mean holding several of them past
	// the cap, and MaxConcurrentDumps already bounds the cost.
	MaxDumpBytes int64

	// MaxConcurrentDumps bounds how many dumps run at once. A request for
	// a path that is already being dumped waits on that dump and does not
	// take a slot. Zero means defaultMaxConcurrentDumps.
	MaxConcurrentDumps int

	// Compression is the codec NARs are served with: "none" (or empty) or
	// "gzip", the codec of the registry's OCI layers. Narinfo then names the
	// compressed file and its FileHash and FileSize; NarHash and NarSize
	// stay those of the NAR.
	Compression string

	// DumpWaitTimeout bounds how long a request waits for a free dump slot.
	// A request that times out, and any request waiting on the same path,
	// is answered 503. Zero means defaultDumpWaitTimeout.
	DumpWaitTimeout time.Duration

	// Origin is the base URL of the upstream cache that /v1/origin_probe
	// measures and /v1/fetch falls back to after the peers. Empty disables
	// probing: the endpoint answers 400 and the origin counters stay
	// untouched.
	Origin string

	// MaxRequestBytes caps a /v1/missing_bytes request body; larger bodies get
	// 413. A paths list costs roughly 500 bytes per store path, so the
	// default fits closures of about 30,000 paths. Zero means
	// defaultMaxRequestBytes.
	MaxRequestBytes int64

	// MaxOriginNARBytes caps the NAR a /v1/origin_probe may download; a
	// narinfo announcing a larger NarSize is refused before the transfer.
	// Zero means defaultMaxOriginNARBytes.
	MaxOriginNARBytes int64

	// CatalogOnly restricts narinfo and NAR serving to store paths the
	// catalog describes, so an origin backed by a whole host store serves
	// only the pinned closures it was preloaded with.
	CatalogOnly bool

	// SignKey, when set, adds a nix Sig line to every narinfo.
	SignKey *SigningKey

	// NixStoreDir is the store directory as Nix on the host sees it, when
	// the agent sees it elsewhere: an agent pod on a Nix node mounts the
	// host /nix/store at another path (-store=/host/nix/store) so that it
	// does not hide the image's own store. Narinfo, GC roots and imports
	// name paths under NixStoreDir. Empty means Store.Dir.
	NixStoreDir string

	// ProcDir is where RunLoadSampler reads stat and meminfo. Empty means
	// /proc.
	ProcDir string

	// Materializer installs fetched NARs; nil disables /v1/fetch.
	Materializer Materializer

	// Peers are peer cache base URLs /v1/fetch tries before the origin, in
	// order. PeersDNS, when set, is resolved on every fetch and each address
	// other than this node's own is tried next, on PeerPort.
	Peers    []string
	PeersDNS string
	PeerPort int

	// FetchWorkers bounds concurrent path downloads in one fetch. Zero
	// means defaultFetchWorkers.
	FetchWorkers int

	// RootsDir holds one GC root symlink per pod, named by pod UID. Empty
	// disables pod roots. PodsDir is the kubelet's pod directory; a root
	// whose pod has no directory there is removed by Reconcile.
	RootsDir string
	PodsDir  string
	// SelfPodUID is the agent's own pod UID (downward API). When set,
	// Reconcile removes nothing unless PodsDir holds it: proof that PodsDir
	// is the kubelet's live pod directory, not a stale or wrong one (#99).
	SelfPodUID string

	// gcMu keeps /v1/gc from removing paths while a fetch has listed the
	// store but not yet rooted its closure.
	gcMu sync.RWMutex
	// rootMu serializes addRoot's check-and-rename of a pod's root.
	rootMu sync.Mutex

	fetchState

	// catalogPaths maps a store basename to its catalog entry, so narinfo
	// and NAR serving can find references, narHash and narSize for a path.
	catalogPaths map[string]closure.Path

	load atomic.Pointer[NodeLoad] // last sampled node load; nil before the first sample

	mu                   sync.Mutex
	dumps                map[string]*dumpCall
	dumpBytes            int64 // total size of the finished dumps in dumps
	dumpSemOnce          sync.Once
	dumpSem              chan struct{} // one token per running dump
	narServed            int64
	bytesServed          int64 // NAR bytes of the NARs served in full
	wireBytesServed      int64 // bytes written for NARs, compressed or not
	narHashMismatches    int64
	originRequests       int64
	originBytes          int64
	originWireBytes      int64
	originVerifyFailures int64
}

// dumpResult is a finished NAR dump kept on disk so waiters can copy the
// same bytes that the narinfo hash describes.
type dumpResult struct {
	file string // the file served: the NAR, or the NAR compressed
	size int64
	hash string // nix base32 of the SHA-256 over the NAR bytes

	fileSize int64  // size of file
	fileHash string // nix base32 of the SHA-256 over file; empty if adopted
}

// gzipDumpPattern names the temp files that hold compressed dumps.
const gzipDumpPattern = "k3snix-nar-gz-"

type dumpCall struct {
	done chan struct{}
	res  dumpResult
	err  error
	refs int       // callers holding res; a held entry is never evicted
	used time.Time // when the last caller released res
}

const (
	// defaultDumpTTL applies when Server.DumpTTL is unset.
	defaultDumpTTL = 5 * time.Minute
	// defaultMaxDumpBytes applies when Server.MaxDumpBytes is unset.
	defaultMaxDumpBytes = 2 << 30
	// defaultMaxConcurrentDumps applies when Server.MaxConcurrentDumps is unset.
	defaultMaxConcurrentDumps = 4
	// defaultDumpWaitTimeout applies when Server.DumpWaitTimeout is unset.
	defaultDumpWaitTimeout = 30 * time.Second
)

var (
	// errDumpBusy reports that no dump slot freed up in time.
	errDumpBusy = errors.New("all dump slots busy")
	// errDumpPanicked is what waiters see when the leader's DumpFunc panics.
	errDumpPanicked = errors.New("dump panicked")
)

// New returns a Server serving storeDir.
func New(storeDir string) *Server {
	return &Server{
		Store:              inventory.New(storeDir),
		DumpFunc:           NARStoreDump,
		DumpTTL:            defaultDumpTTL,
		MaxDumpBytes:       defaultMaxDumpBytes,
		MaxConcurrentDumps: defaultMaxConcurrentDumps,
		DumpWaitTimeout:    defaultDumpWaitTimeout,
		dumps:              map[string]*dumpCall{},
		Log:                log.New(os.Stderr, "k3snix-agent ", log.LstdFlags),
	}
}

// LoadCatalog loads a directory of closure JSON files. It exits non-zero at
// the call site when it fails.
func (s *Server) LoadCatalog(dir string) error {
	cat, err := closure.LoadCatalog(dir)
	if err != nil {
		return err
	}
	s.Catalog = cat
	s.catalogPaths = map[string]closure.Path{}
	for _, c := range cat.Closures() {
		for _, p := range c.Paths {
			base := filepath.Base(p.Path)
			// Closures share paths; keep an entry that carries a hash.
			if prev, ok := s.catalogPaths[base]; ok && prev.NarHashNix32() != "" {
				continue
			}
			s.catalogPaths[base] = p
		}
	}
	return nil
}

// catalogPath returns the catalog entry for a local store path.
func (s *Server) catalogPath(path string) (closure.Path, bool) {
	p, ok := s.catalogPaths[filepath.Base(path)]
	return p, ok
}

// Handler returns the agent's HTTP routes.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", s.handleHealth)
	mux.HandleFunc("/metrics", s.handleMetrics)
	mux.HandleFunc("/v1/missing_bytes", s.handleMissing)
	mux.HandleFunc("/v1/origin_probe", s.handleOriginProbe)
	mux.HandleFunc("/v1/fetch", s.handleFetch)
	mux.HandleFunc("/v1/gc", s.handleGC)
	mux.HandleFunc("/nix-cache-info", s.handleCacheInfo)
	mux.HandleFunc("/", s.handleCache)
	return mux
}

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	fmt.Fprintf(w, "ok store=%s paths=%d\n", s.Store.Dir, s.Store.Count())
}

func (s *Server) handleMetrics(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	narServed, bytesServed, wireBytes := s.narServed, s.bytesServed, s.wireBytesServed
	originRequests, originBytes, originWire := s.originRequests, s.originBytes, s.originWireBytes
	mismatches, verifyFailures := s.narHashMismatches, s.originVerifyFailures
	s.mu.Unlock()
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	fmt.Fprintf(w, "k3snix_nar_served %d\n", narServed)
	fmt.Fprintf(w, "k3snix_nar_bytes_served %d\n", bytesServed)
	fmt.Fprintf(w, "k3snix_nar_wire_bytes_served %d\n", wireBytes)
	fmt.Fprintf(w, "k3snix_nar_hash_mismatches %d\n", mismatches)
	fmt.Fprintf(w, "k3snix_store_paths %d\n", s.Store.Count())
	fmt.Fprintf(w, "k3snix_origin_requests %d\n", originRequests)
	fmt.Fprintf(w, "k3snix_origin_bytes %d\n", originBytes)
	fmt.Fprintf(w, "k3snix_origin_wire_bytes %d\n", originWire)
	fmt.Fprintf(w, "k3snix_origin_verify_failures %d\n", verifyFailures)
	s.writeFetchMetrics(w)
	procstats.Write(w, "k3snix")
}

// defaultMaxRequestBytes applies when Server.MaxRequestBytes is unset.
const defaultMaxRequestBytes = 16 << 20

type MissingReq struct {
	ID    string         `json:"id"`
	Label string         `json:"label"`
	Paths []closure.Path `json:"paths"`
}

// MissingResp uses the HTTP field names, which differ from closure.Missing's
// JSON names, so the mapping happens here at the handler boundary.
type MissingResp struct {
	Bytes      uint64   `json:"bytes"`
	HaveBytes  uint64   `json:"have_bytes"`
	TotalBytes uint64   `json:"total_bytes"`
	HavePaths  int      `json:"have_paths"`
	TotalPaths int      `json:"total_paths"`
	ComputeMS  float64  `json:"compute_ms"` // time spent computing this answer, not a transfer estimate
	Missing    []string `json:"missing"`

	// The node's load (RunLoadSampler), absent until it has been sampled.
	CPUUtil    *float64 `json:"cpu_util,omitempty"`
	MemoryUtil *float64 `json:"mem_util,omitempty"`
}

func (s *Server) handleMissing(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "POST only", http.StatusMethodNotAllowed)
		return
	}
	var req MissingReq
	limit := s.MaxRequestBytes
	if limit <= 0 {
		limit = defaultMaxRequestBytes
	}
	r.Body = http.MaxBytesReader(w, r.Body, limit)
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			http.Error(w, "request body too large", http.StatusRequestEntityTooLarge)
			return
		}
		http.Error(w, "bad request: "+err.Error(), http.StatusBadRequest)
		return
	}

	var c closure.Closure
	switch {
	case len(req.Paths) > 0:
		c = closure.Closure{Paths: req.Paths}
	case req.ID != "":
		if s.Catalog == nil {
			http.Error(w, "unknown closure", http.StatusNotFound)
			return
		}
		var ok bool
		if c, ok = s.Catalog.Lookup(req.ID); !ok {
			http.Error(w, "unknown closure", http.StatusNotFound)
			return
		}
	case req.Label != "":
		if s.Catalog == nil {
			http.Error(w, "unknown closure", http.StatusNotFound)
			return
		}
		var ok bool
		if c, ok = s.Catalog.ByLabel(req.Label); !ok {
			http.Error(w, "unknown closure", http.StatusNotFound)
			return
		}
	default:
		http.Error(w, "one of paths, id or label is required", http.StatusBadRequest)
		return
	}

	start := time.Now()
	m := s.Store.Missing(c)
	resp := MissingResp{
		Bytes:      m.MissingBytes,
		HaveBytes:  m.HaveBytes,
		TotalBytes: m.TotalBytes,
		HavePaths:  m.HavePaths,
		TotalPaths: m.TotalPaths,
		ComputeMS:  float64(time.Since(start).Microseconds()) / 1000,
		Missing:    m.MissingPaths,
	}
	if l := s.currentLoad(); l != nil {
		resp.CPUUtil, resp.MemoryUtil = &l.CPU, &l.Memory
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) handleCacheInfo(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/x-nix-cache-info")
	fmt.Fprintf(w, "StoreDir: %s\nWantMassQuery: 1\nPriority: 30\n", s.nixStoreDir())
}

// nixStoreDir is the store directory Nix on the host uses; see NixStoreDir.
func (s *Server) nixStoreDir() string {
	if s.NixStoreDir != "" {
		return s.NixStoreDir
	}
	return s.Store.Dir
}

func (s *Server) handleCache(w http.ResponseWriter, r *http.Request) {
	p := strings.TrimPrefix(r.URL.Path, "/")
	switch {
	case strings.HasSuffix(p, ".narinfo"):
		hash := strings.TrimSuffix(p, ".narinfo")
		if !validStoreHash(hash) {
			http.NotFound(w, r)
			return
		}
		s.serveNarinfo(w, r, hash)
	case strings.HasPrefix(p, "nar/") && strings.HasSuffix(p, s.narExt()):
		hash := strings.TrimSuffix(strings.TrimPrefix(p, "nar/"), s.narExt())
		if !validStoreHash(hash) {
			http.NotFound(w, r)
			return
		}
		s.serveNAR(w, r, hash)
	default:
		http.NotFound(w, r)
	}
}

// validStoreHash accepts only a full 32-character store hash in the nix
// base32 alphabet. LookupHash matches exactly, so a short probe like
// /a.narinfo can never prefix-match a store path, enumerate the store, or
// trigger a dump; this check keeps malformed URLs away from the lookup and
// the dump path altogether.
func validStoreHash(s string) bool {
	return len(s) == 32 && nixbase32.IsValid(s)
}

// gzipped reports whether NARs are served gzip-compressed.
func (s *Server) gzipped() bool { return s.Compression == "gzip" }

// narExt is the extension of the NAR URLs narinfo names.
func (s *Server) narExt() string {
	if s.gzipped() {
		return ".nar.gz"
	}
	return ".nar"
}

// serveNarinfo answers from the catalog when it records the path's narHash
// and narSize, so a narinfo request never costs a dump; serveNAR then
// refuses any dump that disagrees with those values. Paths the catalog does
// not describe are dumped and described by the dump itself. A compressed
// file's FileHash and FileSize are only known after a dump, so a catalog
// answer leaves them out; Nix treats both as optional and checks NarHash
// after decompressing. Dumping here instead would put the dump and the
// compression behind the fetcher's short narinfo timeout.
func (s *Server) serveNarinfo(w http.ResponseWriter, r *http.Request, hash string) {
	path := s.Store.LookupHash(hash)
	if path == "" {
		http.NotFound(w, r)
		return
	}
	meta, inCatalog := s.catalogPath(path)
	if s.CatalogOnly && !inCatalog {
		http.NotFound(w, r)
		return
	}
	narHash, narSize := meta.NarHashNix32(), int64(meta.NarSize)
	var fileHash string // empty: FileHash and FileSize unknown, left out
	var fileSize int64
	if !s.gzipped() {
		fileHash, fileSize = narHash, narSize
	}
	if narHash == "" || narSize == 0 {
		res, release, err := s.dumpCoalesced(r.Context(), path)
		defer release()
		if err != nil {
			s.logError("narinfo", path, err)
			http.Error(w, err.Error(), dumpErrStatus(err))
			return
		}
		narHash, narSize = res.hash, res.size
		fileHash, fileSize = res.fileHash, res.fileSize
	}
	refs, err := s.references(path)
	if err != nil {
		s.logError("references", path, err)
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/x-nix-narinfo")
	storePath := filepath.Join(s.nixStoreDir(), filepath.Base(path))
	fmt.Fprintf(w, "StorePath: %s\n", storePath)
	fmt.Fprintf(w, "URL: nar/%s%s\n", hash, s.narExt())
	compression := "none"
	if s.gzipped() {
		compression = "gzip"
	}
	fmt.Fprintf(w, "Compression: %s\n", compression)
	if fileHash != "" {
		fmt.Fprintf(w, "FileHash: sha256:%s\n", fileHash)
		fmt.Fprintf(w, "FileSize: %d\n", fileSize)
	}
	fmt.Fprintf(w, "NarHash: sha256:%s\n", narHash)
	fmt.Fprintf(w, "NarSize: %d\n", narSize)
	fmt.Fprintf(w, "References: %s\n", strings.Join(refs, " "))
	if s.SignKey != nil {
		full := make([]string, len(refs))
		for i, ref := range refs {
			full[i] = filepath.Join(s.nixStoreDir(), ref)
		}
		fmt.Fprintf(w, "Sig: %s\n", s.SignKey.Sign(storePath, "sha256:"+narHash, narSize, full))
	}
}

func (s *Server) serveNAR(w http.ResponseWriter, r *http.Request, hash string) {
	path := s.Store.LookupHash(hash)
	if path == "" {
		http.NotFound(w, r)
		return
	}
	meta, inCatalog := s.catalogPath(path)
	if s.CatalogOnly && !inCatalog {
		http.NotFound(w, r)
		return
	}
	res, release, err := s.dumpCoalesced(r.Context(), path)
	defer release()
	if err != nil {
		s.logError("nar", path, err)
		http.Error(w, err.Error(), dumpErrStatus(err))
		return
	}
	if want := meta.NarHashNix32(); want != "" &&
		(res.hash != want || (meta.NarSize != 0 && res.size != int64(meta.NarSize))) {
		s.mu.Lock()
		s.narHashMismatches++
		s.mu.Unlock()
		s.logError("nar", path, fmt.Errorf("dump is sha256:%s (%d bytes), catalog says sha256:%s (%d bytes)",
			res.hash, res.size, want, meta.NarSize))
		http.Error(w, "NAR does not match the catalog narHash", http.StatusInternalServerError)
		return
	}
	f, err := os.Open(res.file)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	defer f.Close()
	w.Header().Set("Content-Type", "application/x-nix-nar")
	w.Header().Set("Content-Length", strconv.FormatInt(res.fileSize, 10))
	w.WriteHeader(http.StatusOK)
	n, _ := io.Copy(w, f)
	s.mu.Lock()
	s.narServed++
	s.wireBytesServed += n
	if n == res.fileSize {
		// A compressed prefix has no NAR size, so only whole NARs count.
		s.bytesServed += res.size
	}
	s.mu.Unlock()
}

// dumpCoalesced returns a finished dump for path and a release func that the
// caller must call once it no longer needs res.file, error or not.
// Overlapping requests call DumpFunc once; waiters copy the file the leader
// produced. An entry is never evicted while a caller holds it, however long
// the dump took. A failed dump is dropped from the cache so the next request
// dumps again. Only the leader takes a dump slot; if it cannot get one
// within DumpWaitTimeout, it and its waiters all fail with errDumpBusy. The
// leader keeps waiting for its slot when its own ctx ends, since waiters may
// still want the dump and a finished dump stays cached for a retry. A
// waiter whose ctx ends stops waiting; the dump carries on for the others.
func (s *Server) dumpCoalesced(ctx context.Context, path string) (dumpResult, func(), error) {
	s.mu.Lock()
	s.evictLocked(time.Now())
	c, ok := s.dumps[path]
	if !ok {
		c = &dumpCall{done: make(chan struct{})}
		s.dumps[path] = c
	}
	c.refs++
	s.mu.Unlock()
	release := func() { s.release(c) }

	if ok {
		select {
		case <-c.done:
			return c.res, release, c.err
		case <-ctx.Done():
			return dumpResult{}, release, ctx.Err()
		}
	}

	releaseSlot, err := s.acquireDumpSlot()
	if err != nil {
		s.finishDump(path, c, dumpResult{}, err)
		return dumpResult{}, release, err
	}
	finished := false
	defer func() {
		if !finished {
			// DumpFunc panicked: fail the waiters instead of leaving them
			// blocked on done, and let the next request dump again.
			s.finishDump(path, c, dumpResult{}, errDumpPanicked)
		}
	}()
	res, err := func() (dumpResult, error) {
		defer releaseSlot()
		return s.dumpOnce(path)
	}()
	s.finishDump(path, c, res, err)
	finished = true
	return res, release, err
}

// finishDump records the leader's result on c and wakes its waiters. A
// failed dump is dropped from the cache so the next request dumps again.
func (s *Server) finishDump(path string, c *dumpCall, res dumpResult, err error) {
	c.res, c.err = res, err
	s.mu.Lock()
	if err != nil {
		delete(s.dumps, path)
	} else {
		s.dumpBytes += res.fileSize
	}
	s.mu.Unlock()
	close(c.done)
}

// acquireDumpSlot waits up to DumpWaitTimeout for one of MaxConcurrentDumps
// slots and returns the func that gives it back. It returns errDumpBusy if
// no slot frees up in time.
func (s *Server) acquireDumpSlot() (func(), error) {
	s.dumpSemOnce.Do(func() {
		n := s.MaxConcurrentDumps
		if n <= 0 {
			n = defaultMaxConcurrentDumps
		}
		s.dumpSem = make(chan struct{}, n)
	})
	wait := s.DumpWaitTimeout
	if wait <= 0 {
		wait = defaultDumpWaitTimeout
	}
	timer := time.NewTimer(wait)
	defer timer.Stop()
	select {
	case s.dumpSem <- struct{}{}:
		return func() { <-s.dumpSem }, nil
	case <-timer.C:
		return nil, errDumpBusy
	}
}

// dumpErrStatus maps a dumpCoalesced error to an HTTP status: 503 when the
// request gave up waiting, 500 when the dump itself failed.
func dumpErrStatus(err error) int {
	if errors.Is(err, errDumpBusy) || errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return http.StatusServiceUnavailable
	}
	return http.StatusInternalServerError
}

// release drops one caller's hold on c and sweeps the cache, so a dump that
// pushed the total over MaxDumpBytes is trimmed as soon as it goes idle.
func (s *Server) release(c *dumpCall) {
	s.mu.Lock()
	defer s.mu.Unlock()
	c.refs--
	c.used = time.Now()
	s.evictLocked(c.used)
}

// evictLocked unlinks idle dumps: first those unused for DumpTTL, then,
// least recently used first, as many as it takes to bring the total under
// MaxDumpBytes. Held entries are skipped; the leader holds its entry until
// after the dump finishes, so running dumps are skipped too. Callers must
// hold s.mu.
func (s *Server) evictLocked(now time.Time) {
	ttl := s.DumpTTL
	if ttl <= 0 {
		ttl = defaultDumpTTL
	}
	limit := s.MaxDumpBytes
	if limit <= 0 {
		limit = defaultMaxDumpBytes
	}

	var idle []string
	for path, c := range s.dumps {
		if c.refs > 0 {
			continue
		}
		if now.Sub(c.used) >= ttl {
			s.dropLocked(path, c)
			continue
		}
		idle = append(idle, path)
	}
	if s.dumpBytes <= limit {
		return
	}
	sort.Slice(idle, func(i, j int) bool {
		return s.dumps[idle[i]].used.Before(s.dumps[idle[j]].used)
	})
	for _, path := range idle {
		if s.dumpBytes <= limit {
			return
		}
		s.dropLocked(path, s.dumps[path])
	}
}

// dropLocked removes a finished dump from the cache and unlinks its file.
// Callers must hold s.mu.
func (s *Server) dropLocked(path string, c *dumpCall) {
	delete(s.dumps, path)
	s.dumpBytes -= c.res.fileSize
	if c.res.file != "" {
		_ = os.Remove(c.res.file)
	}
}

// dumpOnce dumps path to a temp file and hashes the result. The temp file is
// removed when the dump fails, so a partial NAR is never served. Minimal
// images (dockerTools.buildLayeredImage) ship no /tmp, so it is created
// before use.
func (s *Server) dumpOnce(path string) (dumpResult, error) {
	// 0700 is deliberate: single-process container, no shared /tmp.
	if err := os.MkdirAll(os.TempDir(), 0o700); err != nil {
		return dumpResult{}, err
	}
	tmp, err := os.CreateTemp("", "k3snix-nar-")
	if err != nil {
		return dumpResult{}, err
	}
	name := tmp.Name()
	kept := false
	defer func() {
		tmp.Close()
		if !kept {
			os.Remove(name)
		}
	}()

	if err := s.DumpFunc(path, tmp); err != nil {
		return dumpResult{}, fmt.Errorf("dump %s: %w", path, err)
	}
	if _, err := tmp.Seek(0, io.SeekStart); err != nil {
		return dumpResult{}, err
	}
	if s.gzipped() {
		// The NAR file is removed on return; only the compressed one is kept.
		return gzipDump(tmp)
	}
	h := sha256.New()
	size, err := io.Copy(h, tmp)
	if err != nil {
		return dumpResult{}, err
	}
	kept = true
	hash := nixbase32.EncodeToString(h.Sum(nil))
	return dumpResult{file: name, size: size, hash: hash, fileSize: size, fileHash: hash}, nil
}

// gzipWriters reuses compressors: each allocates about 1 MB.
var gzipWriters = sync.Pool{New: func() any { return gzip.NewWriter(nil) }}

// gzipDump compresses nar into a new temp file and describes both. The temp
// file is removed unless compression succeeds.
func gzipDump(nar io.Reader) (dumpResult, error) {
	out, err := os.CreateTemp("", gzipDumpPattern)
	if err != nil {
		return dumpResult{}, err
	}
	h, fh := sha256.New(), sha256.New()
	zw := gzipWriters.Get().(*gzip.Writer)
	defer gzipWriters.Put(zw)
	zw.Reset(io.MultiWriter(out, fh))
	size, err := io.Copy(io.MultiWriter(zw, h), nar)
	if cerr := zw.Close(); err == nil {
		err = cerr
	}
	var fileSize int64
	if err == nil {
		fileSize, err = out.Seek(0, io.SeekCurrent)
	}
	if cerr := out.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		os.Remove(out.Name())
		return dumpResult{}, fmt.Errorf("gzip NAR: %w", err)
	}
	return dumpResult{
		file: out.Name(), size: size, hash: nixbase32.EncodeToString(h.Sum(nil)),
		fileSize: fileSize, fileHash: nixbase32.EncodeToString(fh.Sum(nil)),
	}, nil
}

// adoptDump caches file, the gzip download p was installed from, as p's
// finished dump. The next node to ask for p is then served at once, as
// containerd serves the layer blobs it pulled, instead of waiting for the
// same NAR to be compressed again.
func (s *Server) adoptDump(p closure.Path, file string, fileSize int64) {
	c := &dumpCall{done: make(chan struct{}), used: time.Now(), res: dumpResult{
		file: file, size: int64(p.NarSize), hash: p.NarHashNix32(), fileSize: fileSize,
	}}
	close(c.done)
	path := filepath.Join(s.Store.Dir, filepath.Base(p.Path))
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.dumps[path]; ok {
		os.Remove(file)
		return
	}
	s.dumps[path] = c
	s.dumpBytes += fileSize
	s.evictLocked(c.used)
}

// references returns the sorted basenames a store path refers to: from the
// catalog when the path appears there, else from nix-store. A failed query is
// an error: an empty list would make a client register the path without its
// dependencies (#95).
func (s *Server) references(path string) ([]string, error) {
	var refs []string
	if p, ok := s.catalogPath(path); ok {
		for _, ref := range p.References {
			refs = append(refs, filepath.Base(ref))
		}
	} else {
		// Ask under the name the host's Nix knows: the agent may see the
		// store elsewhere (-nix-store-dir), and the materializer may name
		// another store (tests' chroot stores).
		args := []string{"-q", "--references", filepath.Join(s.nixStoreDir(), filepath.Base(path))}
		if nm, ok := s.Materializer.(NixMaterializer); ok && nm.To != "" {
			args = []string{"--store", nm.To, "-q", "--references", filepath.Join(nm.storeDir(), filepath.Base(path))}
		}
		out, err := exec.Command("nix-store", args...).Output()
		if err != nil {
			return nil, cmdError("nix-store -q --references", err)
		}
		for _, line := range strings.Fields(string(out)) {
			refs = append(refs, filepath.Base(line))
		}
	}
	sort.Strings(refs)
	return refs, nil
}

func (s *Server) logError(kind, path string, err error) {
	if s.Log != nil {
		s.Log.Printf("%s %s: %v", kind, path, err)
	}
}

// NARStoreDump dumps path with nix-store --dump when that binary exists and
// the command succeeds, otherwise with the pure-Go nar writer. If nix-store
// wrote partial output before failing, the target is reset before the
// fallback so the result is never a mixed stream.
func NARStoreDump(path string, w io.Writer) error {
	if _, err := exec.LookPath("nix-store"); err == nil {
		cmd := exec.Command("nix-store", "--dump", path)
		cmd.Stdout = w
		cmd.Stderr = os.Stderr
		if err := cmd.Run(); err == nil {
			return nil
		}
		if rw, ok := w.(interface {
			io.Seeker
			Truncate(int64) error
		}); ok {
			_ = rw.Truncate(0)
			_, _ = rw.Seek(0, io.SeekStart)
		}
	}
	return nar.Write(w, path)
}
