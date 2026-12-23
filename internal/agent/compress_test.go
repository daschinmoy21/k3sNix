package agent

import (
	"bytes"
	"compress/gzip"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync/atomic"
	"testing"

	"k3snix/internal/nixbase32"
)

// serveGzip starts an agent over the fixture's origin store that serves
// NARs gzip-compressed.
func (f fetchFixture) serveGzip(t *testing.T) (*Server, *httptest.Server) {
	t.Helper()
	s, srv := f.serve(t, f.origin, nil)
	s.Compression = "gzip"
	return s, srv
}

func TestGzipNarinfoAndNAR(t *testing.T) {
	f := newFetchFixture(t)
	s, srv := f.serveGzip(t)
	var dumps atomic.Int32
	dump := s.DumpFunc
	s.DumpFunc = func(path string, w io.Writer) error {
		dumps.Add(1)
		return dump(path, w)
	}
	p := f.paths[fLibcName]
	hash := fLibcName[:32]

	code, info := get(t, srv.URL+"/"+hash+".narinfo")
	if code != http.StatusOK {
		t.Fatalf("narinfo status %d", code)
	}
	// Answered from the catalog: dumping and compressing here would run
	// into the fetcher's 5 s narinfo timeout on a big path.
	if n := dumps.Load(); n != 0 {
		t.Fatalf("gzip narinfo dumped %d times, want 0", n)
	}
	fields := parseNarinfoFields(info)
	if fields["Compression"] != "gzip" || fields["URL"] != "nar/"+hash+".nar.gz" {
		t.Fatalf("narinfo %s, want gzip at nar/%s.nar.gz", info, hash)
	}
	if fields["NarHash"] != p.NarHash || fields["NarSize"] != itoa(int64(p.NarSize)) {
		t.Fatalf("narinfo NarHash/NarSize %s %s, want the NAR's %s %d", fields["NarHash"], fields["NarSize"], p.NarHash, p.NarSize)
	}

	code, file := get(t, srv.URL+"/"+fields["URL"])
	if code != http.StatusOK {
		t.Fatalf("NAR status %d", code)
	}
	// Unknown before the dump, so left out; Nix treats them as optional.
	if _, ok := fields["FileHash"]; ok {
		t.Fatalf("narinfo %s has a FileHash; the catalog cannot know the compressed file", info)
	}
	if _, ok := fields["FileSize"]; ok {
		t.Fatalf("narinfo %s has a FileSize; the catalog cannot know the compressed file", info)
	}
	if len(file) >= int(p.NarSize) {
		t.Fatalf("gzip file is %d bytes, NAR %d: libc's 4 KiB of 'c' should compress", len(file), p.NarSize)
	}
	zr, err := gzip.NewReader(bytes.NewReader(file))
	if err != nil {
		t.Fatal(err)
	}
	nar, err := io.ReadAll(zr)
	if err != nil {
		t.Fatal(err)
	}
	if sum := sha256.Sum256(nar); "sha256:"+nixbase32.EncodeToString(sum[:]) != p.NarHash {
		t.Fatal("served file does not gunzip to the catalog NAR")
	}

	// Only the advertised URL is served.
	if code, _ := get(t, srv.URL+"/nar/"+hash+".nar"); code != http.StatusNotFound {
		t.Fatalf("uncompressed NAR status %d from a gzip agent, want 404", code)
	}
	if got := metricValue(t, srv, "k3snix_nar_bytes_served"); got != itoa(int64(p.NarSize)) {
		t.Fatalf("k3snix_nar_bytes_served %s, want the NAR size %d", got, p.NarSize)
	}
	if got := metricValue(t, srv, "k3snix_nar_wire_bytes_served"); got != strconv.Itoa(len(file)) {
		t.Fatalf("k3snix_nar_wire_bytes_served %s, want %d", got, len(file))
	}
}

func TestFetchGzipOriginThenPeer(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serveGzip(t)
	total := f.totalBytes()

	dir1 := t.TempDir()
	n1, srv1 := f.serve(t, dir1, nil)
	n1.Origin = origin.URL
	n1.Compression = "gzip" // and serves gzip to the next node
	n1.DumpFunc = func(path string, w io.Writer) error {
		t.Errorf("%s compressed again; the download should be served as it came", path)
		return NARStoreDump(path, w)
	}
	code, r1, raw := postFetch(t, srv1.URL, `{"label":"app"}`)
	if code != http.StatusOK {
		t.Fatalf("fetch status %d: %s", code, raw)
	}
	f.assertSameNARs(t, dir1)
	// NAR bytes keep their meaning; wire bytes are what gzip left of them.
	if r1.OriginBytes != total || r1.OriginWireBytes <= 0 || r1.OriginWireBytes >= total {
		t.Fatalf("fetch %+v, want %d NAR bytes and fewer on the wire", r1, total)
	}
	if got := metricValue(t, srv1, "k3snix_origin_bytes"); got != itoa(total) {
		t.Fatalf("k3snix_origin_bytes %s, want %d", got, total)
	}
	if got := metricValue(t, srv1, "k3snix_origin_wire_bytes"); got != itoa(r1.OriginWireBytes) {
		t.Fatalf("k3snix_origin_wire_bytes %s, want %d", got, r1.OriginWireBytes)
	}
	if got := metricValue(t, origin, "k3snix_nar_wire_bytes_served"); got != itoa(r1.OriginWireBytes) {
		t.Fatalf("origin served %s wire bytes, the node read %d", got, r1.OriginWireBytes)
	}

	dir2 := t.TempDir()
	n2, srv2 := f.serve(t, dir2, nil)
	n2.Origin = origin.URL
	n2.Peers = []string{srv1.URL}
	code, r2, raw := postFetch(t, srv2.URL, `{"label":"app"}`)
	if code != http.StatusOK {
		t.Fatalf("peer fetch status %d: %s", code, raw)
	}
	f.assertSameNARs(t, dir2)
	if r2.PeerBytes != total || r2.PeerWireBytes != r1.OriginWireBytes || r2.OriginBytes != 0 {
		t.Fatalf("peer fetch %+v, want %d NAR bytes in %d wire bytes from the peer", r2, total, r1.OriginWireBytes)
	}
	if got := metricValue(t, srv2, "k3snix_fetch_peer_wire_bytes"); got != itoa(r2.PeerWireBytes) {
		t.Fatalf("k3snix_fetch_peer_wire_bytes %s, want %d", got, r2.PeerWireBytes)
	}
}

// A peer serving broken gzip is skipped and the origin serves the path.
// A node that serves gzip itself neither keeps nor serves the broken bytes.
func TestFetchFallsBackFromBrokenGzipPeers(t *testing.T) {
	cases := []brokenPeer{
		{name: "truncated gzip", nar: func(b []byte) []byte { return b[:len(b)/2] }, verifyFails: "3"},
		{name: "corrupt gzip", nar: func(b []byte) []byte {
			b = bytes.Clone(b)
			b[len(b)/2] ^= 0xff
			return b
		}, verifyFails: "3"},
		{name: "garbage", nar: func([]byte) []byte { return []byte("not gzip at all") }, verifyFails: "3"},
		{name: "uncompressed NAR under gzip", narinfo: replaceField("Compression", "gzip"), verifyFails: "3"},
		// Wrong codec in narinfo: refused before any NAR is read.
		{name: "unknown codec", narinfo: replaceField("Compression", "xz"), verifyFails: "0"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f := newFetchFixture(t)
			originS, origin := f.serve(t, f.origin, nil)
			honest, honestSrv := f.serve(t, f.origin, nil)
			if tc.nar != nil {
				honest.Compression = "gzip"
			}
			peer := httptest.NewServer(tc.handler(honestSrv.URL))
			t.Cleanup(peer.Close)

			tmp := t.TempDir()
			t.Setenv("TMPDIR", tmp)
			dir := t.TempDir()
			n, srv := f.serve(t, dir, nil)
			n.Compression = "gzip"
			n.Origin = origin.URL
			n.Peers = []string{peer.URL}
			code, r, raw := postFetch(t, srv.URL, `{"label":"app"}`)
			if code != http.StatusOK {
				t.Fatalf("fetch status %d: %s", code, raw)
			}
			// The origin serves uncompressed, so nothing is worth keeping: the
			// only temp files left are the serving agents' own dumps.
			dumps := func(s *Server) int { s.mu.Lock(); defer s.mu.Unlock(); return len(s.dumps) }
			left, _ := filepath.Glob(filepath.Join(tmp, "k3snix-*"))
			if dumps(n) != 0 || len(left) != dumps(originS)+dumps(honest) {
				t.Fatalf("%d dumps kept, temp files %v", dumps(n), left)
			}
			if r.OriginBytes != f.totalBytes() || r.PeerBytes != 0 {
				t.Fatalf("fetch %+v, want every byte from the origin", r)
			}
			if got := metricValue(t, srv, "k3snix_fetch_verify_failures"); got != tc.verifyFails {
				t.Fatalf("k3snix_fetch_verify_failures %s, want %s", got, tc.verifyFails)
			}
			f.assertSameNARs(t, dir)
		})
	}
}

func TestOriginNARProbeGzip(t *testing.T) {
	f := newFetchFixture(t)
	_, origin := f.serveGzip(t)
	s := newServer(t, t.TempDir())
	s.Origin = origin.URL
	srv := httptest.NewServer(s.Handler())
	defer srv.Close()

	code, body := postProbe(t, srv.URL, `{"hash":"`+fLibcName[:32]+`"}`)
	if code != http.StatusOK {
		t.Fatalf("probe status %d: %s", code, body)
	}
	var res OriginNARProbe
	if err := json.Unmarshal(body, &res); err != nil {
		t.Fatal(err)
	}
	if !res.Verified || res.NarSize != int64(f.paths[fLibcName].NarSize) {
		t.Fatalf("probe %+v, want the libc NAR verified", res)
	}
	if got := metricValue(t, srv, "k3snix_origin_bytes"); got != itoa(res.Bytes) {
		t.Fatalf("k3snix_origin_bytes %s, want the uncompressed %d", got, res.Bytes)
	}
	wire, _ := strconv.ParseInt(metricValue(t, srv, "k3snix_origin_wire_bytes"), 10, 64)
	if wire <= 0 || wire >= res.Bytes {
		t.Fatalf("k3snix_origin_wire_bytes %d, want fewer than the %d uncompressed bytes", wire, res.Bytes)
	}
}

// Stock Nix imports a signed closure from a gzip agent: it reads the
// narinfo, gunzips the NAR, and checks NarHash and the signature.
func TestStockNixCopyFromGzipAgent(t *testing.T) {
	if _, err := exec.LookPath("nix"); err != nil {
		t.Skip("nix not on PATH")
	}
	f := newFetchFixture(t)
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	key, err := ParseSigningKey("k3snix-test-1:" + base64.StdEncoding.EncodeToString(priv))
	if err != nil {
		t.Fatal(err)
	}
	// A peer agent, and the origin: an agent in catalog-only mode.
	for _, catalogOnly := range []bool{false, true} {
		t.Run(map[bool]string{false: "peer", true: "origin"}[catalogOnly], func(t *testing.T) {
			// Set up before the server starts: requests come from the nix
			// process, so the race detector sees no ordering with later writes.
			s := newServer(t, f.origin)
			s.Log = log.New(io.Discard, "", 0)
			if err := s.LoadCatalog(f.catDir); err != nil {
				t.Fatal(err)
			}
			s.Compression = "gzip"
			s.NixStoreDir = "/nix/store" // the fixture's catalog names /nix/store paths
			s.SignKey = key
			s.CatalogOnly = catalogOnly
			srv := httptest.NewServer(s.Handler())
			t.Cleanup(srv.Close)

			root := t.TempDir()
			t.Cleanup(func() { chmodTree(root) })
			app := "/nix/store/" + fAppName
			nix := func(args ...string) {
				t.Helper()
				cmd := exec.Command("nix", append([]string{"--extra-experimental-features", "nix-command",
					"--option", "require-sigs", "true",
					"--option", "trusted-public-keys", key.PublicKey()}, args...)...)
				cmd.Env = append(os.Environ(), "XDG_CACHE_HOME="+t.TempDir())
				if out, err := cmd.CombinedOutput(); err != nil {
					t.Fatalf("nix %v: %v\n%s", args, err, out)
				}
			}
			nix("copy", "--from", srv.URL, "--to", root, app)
			nix("store", "verify", "--store", root, "--sigs-needed", "1", "--recursive", app)
			f.assertSameNARs(t, filepath.Join(root, "nix", "store"))
			if got := metricValue(t, srv, "k3snix_nar_served"); got != "3" {
				t.Fatalf("k3snix_nar_served %s, want the 3 gzip NARs nix copied", got)
			}
			if got := metricValue(t, srv, "k3snix_nar_bytes_served"); got != itoa(f.totalBytes()) {
				t.Fatalf("k3snix_nar_bytes_served %s, want %d", got, f.totalBytes())
			}
		})
	}
}
