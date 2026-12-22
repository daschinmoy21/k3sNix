package main

import (
	"flag"
	"io"
	"log"
	"net/http"
	"os"
	"strings"
	"time"

	"k3snix/internal/agent"
)

// probeTimeout bounds the one-shot client so a wedged peer fails the e2e
// smoke instead of hanging the kubectl exec forever. It covers a whole
// /v1/fetch of a closure.
const probeTimeout = 10 * time.Minute

func main() {
	var (
		listen     = flag.String("listen", ":9860", "http listen address")
		store      = flag.String("store", "/nix/store", "nix store directory")
		catalog    = flag.String("catalog", "", "directory of closure JSON files")
		ttl        = flag.Duration("ttl", 2*time.Second, "store listing TTL")
		dumpTTL    = flag.Duration("dump-ttl", 5*time.Minute, "how long an idle NAR dump stays cached")
		dumpBytes  = flag.Int64("dump-cache-bytes", 2<<30, "cap on the total size of cached NAR dumps")
		maxDumps   = flag.Int("max-concurrent-dumps", 4, "cap on NAR dumps running at once")
		dumpWait   = flag.Duration("dump-wait-timeout", 30*time.Second, "how long a request waits for a free dump slot before a 503")
		origin     = flag.String("origin", "", "upstream origin cache base URL for /v1/origin_probe")
		seedByNode = flag.Bool("seed-by-node", false, "seed the store from the label closure according to NODE_NAME")
		seedLabel  = flag.String("seed-label", "e2e", "closure label used when -seed-by-node is set")
		probeURL   = flag.String("probe-url", "", "one-shot client: GET this URL (POST with -probe-body), print the response body, exit")
		probeBody  = flag.String("probe-body", "", "request body for -probe-url; empty body sends GET")
		maxReqBody = flag.Int64("max-request-bytes", 16<<20, "cap on a /v1/missing_bytes request body")
		originNAR  = flag.Int64("origin-max-nar-bytes", 1<<30, "cap on the NAR a /v1/origin_probe may download")
		catOnly    = flag.Bool("catalog-only", false, "serve narinfo and NARs only for store paths in the catalog")
		compress   = flag.String("nar-compression", "none", "codec NARs are served with: none or gzip")
		signKey    = flag.String("sign-key-file", "", "nix secret key file used to sign narinfo (nix key generate-secret)")
		material   = flag.String("materialize", "", "enable /v1/fetch: \"dir\" unpacks NARs into -store, \"nix\" imports them with nix copy")
		peers      = flag.String("peers", "", "comma-separated peer cache URLs /v1/fetch tries before the origin")
		peersDNS   = flag.String("peers-dns", "", "DNS name whose addresses, except this node's, are peer caches")
		peerPort   = flag.Int("peer-port", 9860, "agent port on the -peers-dns addresses")
		workers    = flag.Int("fetch-workers", 4, "concurrent NAR downloads in one fetch")
		nixStore   = flag.String("nix-store-dir", "", "the store directory as Nix on the host sees it, when -store is a mount of it elsewhere (default: -store)")
		loadEvery  = flag.Duration("load-interval", 5*time.Second, "how often node CPU and memory use are sampled for missing_bytes replies; 0 disables")
		rootsDir   = flag.String("gcroots-dir", "", "directory of per-pod GC roots (under /nix/var/nix/gcroots with -materialize=nix)")
		podsDir    = flag.String("kubelet-pods-dir", "", "the kubelet's pod directory; roots of pods missing from it are removed")
		podUID     = flag.String("pod-uid", os.Getenv("POD_UID"), "this agent's own pod UID (default $POD_UID); roots are only removed while -kubelet-pods-dir holds it")
		reconcile  = flag.Duration("gcroots-interval", 10*time.Second, "how often roots of deleted pods are removed")
	)
	flag.Parse()

	if *probeURL != "" {
		probe(*probeURL, *probeBody)
		return
	}

	s := agent.New(*store)
	s.Store.TTL = *ttl
	s.DumpTTL = *dumpTTL
	s.MaxDumpBytes = *dumpBytes
	s.MaxConcurrentDumps = *maxDumps
	s.DumpWaitTimeout = *dumpWait
	s.Origin = *origin
	s.MaxOriginNARBytes = *originNAR
	if *catOnly && *catalog == "" {
		log.Fatal("-catalog-only requires -catalog")
	}
	s.CatalogOnly = *catOnly
	if *compress != "none" && *compress != "gzip" {
		log.Fatalf("-nar-compression %q: want none or gzip", *compress)
	}
	s.Compression = *compress
	if *signKey != "" {
		key, err := agent.LoadSigningKey(*signKey)
		if err != nil {
			log.Fatalf("sign key %s: %v", *signKey, err)
		}
		s.SignKey = key
		log.Printf("signing narinfo with %s", key.PublicKey())
	}
	if *catalog != "" {
		if err := s.LoadCatalog(*catalog); err != nil {
			log.Fatalf("catalog %s: %v", *catalog, err)
		}
		log.Printf("catalog loaded from %s", *catalog)
	}
	s.NixStoreDir = *nixStore
	if s.NixStoreDir == "" {
		s.NixStoreDir = *store
	}
	switch *material {
	case "":
	case "dir":
		d := agent.DirMaterializer{Dir: *store}
		stale, err := d.RemoveStale()
		if len(stale) > 0 {
			log.Printf("removed %d restores an earlier agent left unfinished: %v", len(stale), stale)
		}
		if err != nil {
			// A leftover only wastes disk; not starting would be worse.
			log.Printf("warning: remove stale restores: %v", err)
		}
		s.Materializer = d
	case "nix":
		s.Materializer = agent.NixMaterializer{StoreDir: s.NixStoreDir}
	default:
		log.Fatalf("-materialize %q: want dir or nix", *material)
	}
	for _, p := range strings.Split(*peers, ",") {
		if p = strings.TrimSpace(p); p != "" {
			s.Peers = append(s.Peers, p)
		}
	}
	s.PeersDNS = *peersDNS
	s.PeerPort = *peerPort
	s.FetchWorkers = *workers
	if *loadEvery > 0 {
		go s.RunLoadSampler(*loadEvery, nil)
	}
	s.RootsDir = *rootsDir
	s.PodsDir = *podsDir
	s.SelfPodUID = *podUID
	if *podsDir != "" && *podUID == "" {
		log.Print("-kubelet-pods-dir without -pod-uid: a wrong pods dir would drop every pod root")
	}
	if *rootsDir != "" && *podsDir != "" {
		go s.RunReconciler(*reconcile, nil)
	}
	if *seedByNode {
		seed(s, *seedLabel)
	}
	if err := s.Store.Refresh(); err != nil {
		log.Printf("store listing: %v (will retry on demand)", err)
	} else {
		log.Printf("store %s: %d paths", s.Store.Dir, s.Store.Count())
	}

	s.MaxRequestBytes = *maxReqBody
	srv := &http.Server{
		Addr:              *listen,
		Handler:           s.Handler(),
		ReadHeaderTimeout: 5 * time.Second,
	}
	log.Printf("k3snix-agent listening on %s (pid %d)", *listen, os.Getpid())
	log.Fatal(srv.ListenAndServe())
}

// seed fills the store for this node's role and logs one line with the
// role, the number of created paths, and the closure fingerprint.
func seed(s *agent.Server, label string) {
	node := os.Getenv("NODE_NAME")
	if node == "" {
		log.Fatal("seed-by-node requires NODE_NAME")
	}
	if s.Catalog == nil {
		log.Fatal("seed-by-node requires a catalog (-catalog)")
	}
	c, ok := s.Catalog.ByLabel(label)
	if !ok {
		log.Fatalf("seed: catalog has no closure labeled %q", label)
	}
	role, created, err := agent.SeedByNode(s.Store.Dir, node, c)
	if err != nil {
		log.Fatalf("seed: %v", err)
	}
	log.Printf("seed node=%s role=%s paths=%d fingerprint=%s", node, role, created, c.Fingerprint())
}

// probe sends a single HTTP request and streams the response body to
// stdout. It exists so the e2e smoke can use kubectl exec as an HTTP
// client: the agent image ships no shell or other HTTP tools.
func probe(url, body string) {
	var (
		req *http.Request
		err error
	)
	if body == "" {
		req, err = http.NewRequest(http.MethodGet, url, nil)
	} else {
		req, err = http.NewRequest(http.MethodPost, url, strings.NewReader(body))
		if err == nil {
			req.Header.Set("Content-Type", "application/json")
		}
	}
	if err != nil {
		log.Fatalf("probe %s: %v", url, err)
	}
	client := &http.Client{Timeout: probeTimeout}
	resp, err := client.Do(req)
	if err != nil {
		log.Fatalf("probe %s: %v", url, err)
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(resp.Body)
	if err != nil {
		log.Fatalf("probe %s: %v", url, err)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		os.Stderr.Write(out)
		log.Fatalf("probe %s: status %d", url, resp.StatusCode)
	}
	os.Stdout.Write(out)
}
