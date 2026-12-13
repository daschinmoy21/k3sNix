package lrscheduler

import (
	"context"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

// fakeRegistry serves the Distribution API calls the poller makes:
//   - k3snix-oci/share-a with a fine, a coarse and a latest tag;
//   - k3snix-oci/gone, deleted after the catalog listed it, so its tags
//     answer 404, as during a registry reset (#60);
//   - k3snix-oci/flaky, whose tag v1 answers 500 while broken is set, and
//     share-a gains a tag v2 meanwhile.
func fakeRegistry(t *testing.T) (srv *httptest.Server, broken *atomic.Bool) {
	t.Helper()
	broken = &atomic.Bool{}
	fine := `{"schemaVersion":2,"layers":[{"digest":"sha256:aa","size":5000000},{"digest":"sha256:bb","size":15000000}]}`
	manifests := map[string]string{
		"k3snix-oci/share-a/manifests/fine":   fine,
		"k3snix-oci/share-a/manifests/latest": fine,
		"k3snix-oci/share-a/manifests/coarse": `{"schemaVersion":2,"layers":[{"digest":"sha256:cc","size":20000000}]}`,
		"k3snix-oci/share-a/manifests/v2":     `{"schemaVersion":2,"layers":[{"digest":"sha256:ee","size":3000}]}`,
		"k3snix-oci/flaky/manifests/v1":       `{"schemaVersion":2,"layers":[{"digest":"sha256:dd","size":1000}]}`,
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/v2/_catalog", func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"repositories":["k3snix-oci/flaky","k3snix-oci/gone","k3snix-oci/share-a"]}`))
	})
	mux.HandleFunc("/v2/k3snix-oci/share-a/tags/list", func(w http.ResponseWriter, r *http.Request) {
		tags := `"fine","coarse","latest"`
		if broken.Load() {
			tags += `,"v2"` // pushed while flaky is broken
		}
		w.Write([]byte(`{"name":"k3snix-oci/share-a","tags":[` + tags + `]}`))
	})
	mux.HandleFunc("/v2/k3snix-oci/flaky/tags/list", func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"name":"k3snix-oci/flaky","tags":["v1"]}`))
	})
	mux.HandleFunc("/v2/k3snix-oci/", func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.Header.Get("Accept"), "application/vnd.docker.distribution.manifest.v2+json") {
			http.Error(w, "schema 1 only", http.StatusNotAcceptable)
			return
		}
		path := strings.TrimPrefix(r.URL.Path, "/v2/")
		if strings.HasPrefix(path, "k3snix-oci/flaky/") && broken.Load() {
			http.Error(w, "storage error", http.StatusInternalServerError)
			return
		}
		m, ok := manifests[path]
		if !ok {
			http.NotFound(w, r)
			return
		}
		w.Write([]byte(m))
	})
	srv = httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv, broken
}

func TestRefreshRecordsEveryTagsLayersByImageName(t *testing.T) {
	srv, _ := fakeRegistry(t)
	host := strings.TrimPrefix(srv.URL, "http://")
	r := NewRegistry(host)

	if err := r.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	for ref, want := range map[string][]Layer{
		host + "/k3snix-oci/share-a:fine":   {{"sha256:aa", 5e6}, {"sha256:bb", 15e6}},
		host + "/k3snix-oci/share-a:coarse": {{"sha256:cc", 20e6}},
		// Kubernetes runs an untagged image as :latest.
		host + "/k3snix-oci/share-a": {{"sha256:aa", 5e6}, {"sha256:bb", 15e6}},
		// Tag and digest: the kubelet lists the image under its tag too.
		host + "/k3snix-oci/share-a:fine@sha256:ff": {{"sha256:aa", 5e6}, {"sha256:bb", 15e6}},
		// Images from elsewhere, by digest alone or unknown ones have no layers.
		"docker.io/library/busybox:1":          nil,
		host + "/k3snix-oci/share-a@sha256:ff": nil,
		host + "/k3snix-oci/share-b:fine":      nil,
	} {
		if got := r.Layers(ref); !reflect.DeepEqual(got, want) {
			t.Errorf("Layers(%q) = %v, want %v", ref, got, want)
		}
	}
}

func TestRefreshKeepsGoingPastATagThatFails(t *testing.T) {
	srv, broken := fakeRegistry(t)
	host := strings.TrimPrefix(srv.URL, "http://")
	r := NewRegistry(host)
	if err := r.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}

	broken.Store(true)
	if err := r.Refresh(context.Background()); err == nil {
		t.Fatal("Refresh with a failing tag returned no error")
	}
	// The failing tag keeps its last known layers, and the rest are read.
	if got := r.Layers(host + "/k3snix-oci/flaky:v1"); !reflect.DeepEqual(got, []Layer{{"sha256:dd", 1000}}) {
		t.Errorf("flaky:v1 = %v after a failed read, want its last known layers", got)
	}
	if got := r.Layers(host + "/k3snix-oci/share-a:v2"); !reflect.DeepEqual(got, []Layer{{"sha256:ee", 3000}}) {
		t.Errorf("share-a:v2 = %v, want it read past the failing tag", got)
	}
}
