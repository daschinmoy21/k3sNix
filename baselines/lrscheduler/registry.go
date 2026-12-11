package lrscheduler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"k8s.io/klog/v2"
)

// PollInterval is how often the registry is read again (Sec. V-1).
const PollInterval = 10 * time.Second

// Registry holds the layers of every image in one plain-HTTP registry,
// read through the Distribution API (Sec. V-1): /v2/_catalog for the
// repositories, then each repository's tags and manifests.
//
// Deviation: the paper keeps this in a cache.json file; nothing else reads
// it here, so it stays in memory.
type Registry struct {
	host   string
	client *http.Client

	mu     sync.RWMutex
	images map[string][]Layer // "repo:tag"; nil until the catalog is read
}

// NewRegistry returns a Registry for host:port, empty until Refresh.
func NewRegistry(host string) *Registry {
	return &Registry{host: host, client: &http.Client{Timeout: PollInterval}}
}

// Layers returns the layers of image, a reference such as
// host:port/repo:tag; an untagged one is :latest, as Kubernetes runs it, and
// repo:tag@digest is looked up by its tag. An image from another registry,
// named by digest alone or not in the registry has none.
func (r *Registry) Layers(image string) []Layer {
	rest, ok := strings.CutPrefix(image, r.host+"/")
	if !ok {
		return nil
	}
	rest, digest, _ := strings.Cut(rest, "@")
	tagged := strings.Contains(rest[strings.LastIndex(rest, "/")+1:], ":")
	switch {
	case !tagged && digest != "":
		return nil
	case !tagged:
		rest += ":latest"
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.images[rest]
}

// Loaded reports whether the registry's catalog has been read.
func (r *Registry) Loaded() bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.images != nil
}

// Run refreshes the registry every PollInterval until ctx ends.
func (r *Registry) Run(ctx context.Context) {
	for {
		if err := r.Refresh(ctx); err != nil {
			klog.ErrorS(err, "LRScheduler: registry refresh", "registry", r.host)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(PollInterval):
		}
	}
}

// errGone is a 404: a repository or tag deleted after it was listed, as
// when the registry is reset (#60). Refresh skips it.
var errGone = errors.New("not found")

// Refresh reads every repository's tags and their layers. A repository or
// tag that fails otherwise than with a 404 keeps its last known layers, the
// rest are read, and the errors are returned once the new layers are stored.
// If the catalog itself fails, nothing changes.
//
// shortcut: reads only the first page of /v2/_catalog (100 repositories by
// default); follow its Link header if a registry ever holds more.
//
// Deviation: only single-platform manifests are read. The registry answers
// an OCI index with 404 when the client does not accept indexes, so a
// multi-platform OCI image is skipped as gone. The baseline images are
// pushed by skopeo as single-platform Docker manifests.
func (r *Registry) Refresh(ctx context.Context) error {
	var catalog struct{ Repositories []string }
	if err := r.get(ctx, "/v2/_catalog", &catalog); err != nil {
		return err
	}
	r.mu.RLock()
	old := r.images
	r.mu.RUnlock()
	images := map[string][]Layer{}
	var errs []error
	for _, repo := range catalog.Repositories {
		var tags struct{ Tags []string }
		if err := r.get(ctx, "/v2/"+repo+"/tags/list", &tags); errors.Is(err, errGone) {
			continue
		} else if err != nil {
			errs = append(errs, err)
			for ref, layers := range old {
				if strings.HasPrefix(ref, repo+":") {
					images[ref] = layers
				}
			}
			continue
		}
		for _, tag := range tags.Tags {
			var m struct {
				Layers []struct {
					Digest string
					Size   int64
				}
			}
			if err := r.get(ctx, "/v2/"+repo+"/manifests/"+tag, &m); errors.Is(err, errGone) {
				continue
			} else if err != nil {
				errs = append(errs, err)
				if layers, ok := old[repo+":"+tag]; ok {
					images[repo+":"+tag] = layers
				}
				continue
			}
			layers := make([]Layer, len(m.Layers))
			for i, l := range m.Layers {
				layers[i] = Layer{l.Digest, l.Size}
			}
			images[repo+":"+tag] = layers
		}
	}
	r.mu.Lock()
	r.images = images
	r.mu.Unlock()
	return errors.Join(errs...)
}

func (r *Registry) get(ctx context.Context, path string, v any) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+r.host+path, nil)
	if err != nil {
		return err
	}
	// Single-platform manifests, Docker or OCI; both list their layers.
	req.Header.Set("Accept", "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json")
	resp, err := r.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return fmt.Errorf("GET %s: %w", path, errGone)
	}
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s: %s", path, resp.Status)
	}
	return json.NewDecoder(resp.Body).Decode(v)
}
