package closure

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeCatalog(t *testing.T, docs map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	for name, doc := range docs {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(doc), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestCatalogLabelConflict(t *testing.T) {
	// One label naming two different closures is ambiguous; loading fails
	// and names the label and the file that introduced the conflict.
	dir := writeCatalog(t, map[string]string{
		"a.json": `{"label": "web", "paths": [
			{"path": "/nix/store/99999999999999999999999999999999-r1", "narSize": 100, "narHash": "sha256:one", "references": []}
		]}`,
		"b.json": `{"label": "web", "paths": [
			{"path": "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-r2", "narSize": 200, "narHash": "sha256:two", "references": []}
		]}`,
	})
	_, err := LoadCatalog(dir)
	if err == nil {
		t.Fatal("LoadCatalog accepted one label for two closures")
	}
	for _, want := range []string{`"web"`, "b.json"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error %q does not mention %s", err, want)
		}
	}
}

func TestCatalogRepeatedLabelSameClosure(t *testing.T) {
	// The same closure under the same label in two files is a duplicate,
	// not a conflict.
	doc := `{"label": "web", "paths": [
		{"path": "/nix/store/99999999999999999999999999999999-r1", "narSize": 100, "narHash": "sha256:one", "references": []}
	]}`
	cat, err := LoadCatalog(writeCatalog(t, map[string]string{"a.json": doc, "b.json": doc}))
	if err != nil {
		t.Fatalf("LoadCatalog: %v", err)
	}
	c, ok := cat.ByLabel("web")
	if !ok {
		t.Fatal("ByLabel(web) failed")
	}
	if len(c.Paths) != 1 || c.Paths[0].Path != "/nix/store/99999999999999999999999999999999-r1" {
		t.Fatalf("ByLabel(web) = %+v", c)
	}
	if len(cat.byFingerprint) != 1 {
		t.Fatalf("stored fingerprints = %d, want 1", len(cat.byFingerprint))
	}
}

func TestCatalogClosures(t *testing.T) {
	dir := writeCatalog(t, map[string]string{
		"a.json":       `{"label":"a","paths":[{"path":"/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a","narSize":1}]}`,
		"a-again.json": `{"label":"a2","paths":[{"path":"/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a","narSize":1}]}`,
		"b.json":       `{"label":"b","paths":[{"path":"/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b","narSize":2}]}`,
	})
	cat, err := LoadCatalog(dir)
	if err != nil {
		t.Fatal(err)
	}
	if got := len(cat.Closures()); got != 2 {
		t.Fatalf("Closures() = %d, want 2 (one per fingerprint)", got)
	}
}

func TestCatalogByRoot(t *testing.T) {
	dir := writeCatalog(t, map[string]string{
		"web.json": `{"label": "web", "root": "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-r1-web", "paths": [
			{"path": "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-r1-web", "narSize": 100}
		]}`,
	})
	cat, err := LoadCatalog(dir)
	if err != nil {
		t.Fatal(err)
	}
	c, ok := cat.ByRoot("/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-r1-web")
	if !ok || c.Label != "web" {
		t.Fatalf("ByRoot = %+v, %v; want the web closure", c, ok)
	}
	if _, ok := cat.ByRoot("/nix/store/cccccccccccccccccccccccccccccccc-r2-other"); ok {
		t.Fatal("ByRoot found a root no manifest records")
	}
}

func TestCatalogRootConflict(t *testing.T) {
	dir := writeCatalog(t, map[string]string{
		"a.json": `{"label": "a", "root": "/nix/store/99999999999999999999999999999999-r1", "paths": [{"path": "/nix/store/99999999999999999999999999999999-r1", "narSize": 1}]}`,
		"b.json": `{"label": "b", "root": "/nix/store/99999999999999999999999999999999-r1", "paths": [{"path": "/nix/store/99999999999999999999999999999999-r1", "narSize": 2}]}`,
	})
	if _, err := LoadCatalog(dir); err == nil || !strings.Contains(err.Error(), "/nix/store/99999999999999999999999999999999-r1") {
		t.Fatalf("LoadCatalog error %v, want a root conflict naming the root", err)
	}
}

// #93: the agent slices a 32-character hash out of every store path it
// fetches, so a catalog naming anything else fails to load, naming the file
// and the path, instead of crashing the agent mid-fetch.
func TestCatalogRejectsNamesThatAreNotStorePaths(t *testing.T) {
	const good = "/nix/store/99999999999999999999999999999999-r1"
	for name, bad := range map[string]string{
		"short path":     `{"label": "bad", "paths": [{"path": "/nix/store/short", "narSize": 1}]}`,
		"no dash":        `{"label": "bad", "paths": [{"path": "/nix/store/99999999999999999999999999999999xr1", "narSize": 1}]}`,
		"hash not nix32": `{"label": "bad", "paths": [{"path": "/nix/store/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-r1", "narSize": 1}]}`,
		"empty name":     `{"label": "bad", "paths": [{"path": "/nix/store/99999999999999999999999999999999-", "narSize": 1}]}`,
		"bad reference":  `{"label": "bad", "paths": [{"path": "` + good + `", "narSize": 1, "references": ["/nix/store/x"]}]}`,
		"bad root":       `{"label": "bad", "root": "/nix/store/x", "paths": [{"path": "` + good + `", "narSize": 1}]}`,
		"path-info doc":  `{"/nix/store/short": {"narSize": 1}}`,
	} {
		t.Run(name, func(t *testing.T) {
			_, err := LoadCatalog(writeCatalog(t, map[string]string{"bad.json": bad}))
			if err == nil || !strings.Contains(err.Error(), "bad.json") || !strings.Contains(err.Error(), "is not a store path") {
				t.Fatalf("LoadCatalog: %v, want an error naming bad.json and the path", err)
			}
		})
	}
}
