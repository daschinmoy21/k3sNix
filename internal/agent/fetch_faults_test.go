package agent

import (
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// brokenPeer proxies to an honest agent but breaks one part of the
// binary-cache protocol. Each case must leave the fetch to the origin with
// the store holding exactly the catalog NARs.
type brokenPeer struct {
	name string
	// narinfo rewrites the honest narinfo body; nil passes it through.
	narinfo func(string) string
	// nar rewrites the honest NAR body; nil passes it through.
	nar func([]byte) []byte
	// status, when non-zero, answers every request with this code.
	status int
	// narinfoStatus, when non-zero, answers only narinfo requests with it.
	narinfoStatus int
	// verifyFails is how many NARs the fetcher must reject.
	verifyFails string
}

func (b brokenPeer) handler(honest string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if b.status != 0 {
			http.Error(w, "injected", b.status)
			return
		}
		isNarinfo := strings.HasSuffix(r.URL.Path, ".narinfo")
		if isNarinfo && b.narinfoStatus != 0 {
			http.Error(w, "injected", b.narinfoStatus)
			return
		}
		resp, err := http.Get(honest + r.URL.Path)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode == http.StatusOK {
			switch {
			case isNarinfo && b.narinfo != nil:
				body = []byte(b.narinfo(string(body)))
			case strings.HasPrefix(r.URL.Path, "/nar/") && b.nar != nil:
				body = b.nar(body)
			}
		}
		w.WriteHeader(resp.StatusCode)
		w.Write(body)
	})
}

func replaceField(field, value string) func(string) string {
	return func(info string) string {
		var out []string
		for _, line := range strings.Split(info, "\n") {
			if strings.HasPrefix(line, field+": ") {
				line = field + ": " + value
			}
			out = append(out, line)
		}
		return strings.Join(out, "\n")
	}
}

func TestFetchFallsBackFromBrokenPeers(t *testing.T) {
	cases := []brokenPeer{
		{name: "truncated NAR", nar: func(b []byte) []byte { return b[:len(b)/2] }, verifyFails: "3"},
		{name: "oversized NAR", nar: func(b []byte) []byte { return append(b, make([]byte, 64)...) }, verifyFails: "3"},
		{name: "empty NAR", nar: func([]byte) []byte { return nil }, verifyFails: "3"},
		{name: "500 on everything", status: http.StatusInternalServerError, verifyFails: "0"},
		{name: "503 on narinfo", narinfoStatus: http.StatusServiceUnavailable, verifyFails: "0"},
		{name: "narinfo for another path", narinfo: replaceField("StorePath", "/nix/store/dddddddddddddddddddddddddddddddd-other"), verifyFails: "0"},
		{name: "narinfo with an absolute URL", narinfo: replaceField("URL", "http://evil.example/nar/x.nar"), verifyFails: "0"},
		{name: "narinfo with a rooted URL", narinfo: replaceField("URL", "/etc/passwd"), verifyFails: "0"},
		{name: "compressed narinfo", narinfo: replaceField("Compression", "xz"), verifyFails: "0"},
		{name: "narinfo without URL", narinfo: replaceField("URL", ""), verifyFails: "0"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f := newFetchFixture(t)
			_, origin := f.serve(t, f.origin, nil)
			_, honest := f.serve(t, f.origin, nil)
			peer := httptest.NewServer(tc.handler(honest.URL))
			t.Cleanup(peer.Close)

			dir := t.TempDir()
			n, srv := f.serve(t, dir, nil)
			n.Origin = origin.URL
			n.Peers = []string{peer.URL}
			code, r, raw := postFetch(t, srv.URL, `{"label":"app"}`)
			if code != http.StatusOK {
				t.Fatalf("fetch status %d: %s", code, raw)
			}
			if r.OriginBytes != f.totalBytes() || r.PeerBytes != 0 {
				t.Fatalf("fetch %+v, want every byte from the origin", r)
			}
			if got := metricValue(t, srv, "k3snix_fetch_verify_failures"); got != tc.verifyFails {
				t.Fatalf("k3snix_fetch_verify_failures %s, want %s", got, tc.verifyFails)
			}
			if got := metricValue(t, srv, "k3snix_fetch_peer_bytes"); got != "0" {
				t.Fatalf("k3snix_fetch_peer_bytes %s, want 0", got)
			}
			f.assertSameNARs(t, dir)
		})
	}
}

func TestFetchFallsBackFromUnreachablePeer(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serve(t, f.origin, nil)
	dir := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	n.Peers = []string{"http://127.0.0.1:1"} // nothing listens on port 1
	code, r, raw := postFetch(t, srv.URL, `{"label":"app"}`)
	if code != http.StatusOK {
		t.Fatalf("fetch status %d: %s", code, raw)
	}
	if r.OriginBytes != f.totalBytes() {
		t.Fatalf("fetch %+v, want every byte from the origin", r)
	}
	f.assertSameNARs(t, dir)
}

// A corrupt origin with no peer must fail the fetch and publish nothing.
func TestFetchFailsOnCorruptOriginAndLeavesNoPartialPath(t *testing.T) {
	f := newFetchFixture(t)
	_, honest := f.serve(t, f.origin, nil)
	bad := httptest.NewServer(brokenPeer{nar: func(b []byte) []byte {
		b[len(b)-1] ^= 0xff
		return b
	}}.handler(honest.URL))
	t.Cleanup(bad.Close)

	dir := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = bad.URL
	code, _, raw := postFetch(t, srv.URL, `{"label":"app"}`)
	if code != http.StatusBadGateway {
		t.Fatalf("fetch status %d, want 502: %s", code, raw)
	}
	if !strings.Contains(raw, "no source served the path") {
		t.Fatalf("fetch error %q does not name the cause", raw)
	}
	ents, _ := os.ReadDir(dir)
	if len(ents) != 0 {
		t.Fatalf("store holds %d entries after a failed fetch", len(ents))
	}
	if got := metricValue(t, srv, "k3snix_fetch_failures"); got != "1" {
		t.Fatalf("k3snix_fetch_failures %s, want 1", got)
	}
}

// When the origin fails part way through a closure, the paths that did
// verify stay, and a retry downloads only the rest.
func TestFetchRetryAfterMidClosureFailureFetchesOnlyTheRest(t *testing.T) {
	f := newFetchFixture(t)
	var failApp atomic.Bool
	failApp.Store(true)
	appHash := fAppName[:32]
	_, origin := f.serve(t, f.origin, func(h http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if failApp.Load() && strings.Contains(r.URL.Path, appHash) {
				http.Error(w, "injected", http.StatusInternalServerError)
				return
			}
			h.ServeHTTP(w, r)
		})
	})

	dir := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	code, _, raw := postFetch(t, srv.URL, `{"label":"app"}`)
	if code != http.StatusBadGateway {
		t.Fatalf("first fetch status %d, want 502: %s", code, raw)
	}
	if _, err := os.Stat(dir + "/" + fAppName); !os.IsNotExist(err) {
		t.Fatalf("app is visible after its fetch failed: %v", err)
	}

	failApp.Store(false)
	code, r, raw := postFetch(t, srv.URL, `{"label":"app"}`)
	if code != http.StatusOK {
		t.Fatalf("retry status %d: %s", code, raw)
	}
	want := int64(f.paths[fAppName].NarSize)
	if r.FetchedBytes != want || r.LocalHits != 2 {
		t.Fatalf("retry %+v, want only app's %d bytes and 2 local hits", r, want)
	}
	f.assertSameNARs(t, dir)
}

func TestFetchUnknownClosureIs404(t *testing.T) {
	f := newFetchFixture(t)
	_, srv := f.serve(t, t.TempDir(), nil)
	for _, body := range []string{
		`{"label":"nope"}`,
		`{"id":"0000000000000000"}`,
		`{"root":"/nix/store/dddddddddddddddddddddddddddddddd-nope"}`,
	} {
		if code, _, raw := postFetch(t, srv.URL, body); code != http.StatusNotFound {
			t.Errorf("%s: status %d, want 404: %s", body, code, raw)
		}
	}
}

func TestGCRefusedOnNixStore(t *testing.T) {
	f := newFetchFixture(t)
	s, srv := f.serve(t, t.TempDir(), nil)
	s.Materializer = NixMaterializer{StoreDir: "/nix/store"}
	resp, err := http.Post(srv.URL+"/v1/gc", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest || !strings.Contains(string(body), "nix-collect-garbage") {
		t.Fatalf("gc on a nix store: %d %q, want 400 naming nix-collect-garbage", resp.StatusCode, body)
	}
}

// #91: a peer that accepts connections and never answers costs a fetch one
// narinfo timeout, not one per path. The fixture's three paths form a
// chain, so they are fetched in three rounds.
func TestFetchSkipsATimedOutPeerForTheRestOfTheFetch(t *testing.T) {
	old := fetchNarinfoTimeout
	fetchNarinfoTimeout = time.Second
	t.Cleanup(func() { fetchNarinfoTimeout = old })

	hole, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { hole.Close() })
	go func() {
		var held []net.Conn
		defer func() {
			for _, c := range held {
				c.Close()
			}
		}()
		for {
			c, err := hole.Accept()
			if err != nil {
				return
			}
			held = append(held, c)
		}
	}()

	f := newFetchFixture(t)
	_, origin := f.serve(t, f.origin, nil)
	dir := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	n.Peers = []string{"http://" + hole.Addr().String()}
	start := time.Now()
	code, r, raw := postFetch(t, srv.URL, `{"label":"app"}`)
	took := time.Since(start)
	if code != http.StatusOK || r.OriginBytes != f.totalBytes() {
		t.Fatalf("fetch status %d: %s", code, raw)
	}
	if took >= 2*fetchNarinfoTimeout {
		t.Fatalf("fetch took %v, want about one %v timeout for the dead peer", took, fetchNarinfoTimeout)
	}
	f.assertSameNARs(t, dir)
}

// #92: without -gcroots-dir no pod holds a root, so a GC would delete every
// path the store holds. It is refused and removes nothing.
func TestGCRefusedWithoutRootsDir(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serve(t, f.origin, nil)
	dir := t.TempDir()
	n, srv := f.serve(t, dir, nil)
	n.Origin = origin.URL
	if code, _, raw := postFetch(t, srv.URL, `{"label":"app"}`); code != http.StatusOK {
		t.Fatalf("fetch: %d %s", code, raw)
	}
	resp, err := http.Post(srv.URL+"/v1/gc", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest || !strings.Contains(string(body), "-gcroots-dir") {
		t.Fatalf("gc without -gcroots-dir: %d %q, want 400 naming -gcroots-dir", resp.StatusCode, body)
	}
	f.assertSameNARs(t, dir)
}
