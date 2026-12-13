package lrscheduler

import (
	"context"
	"fmt"
	"math"
	"os"
	"strings"
	"sync"

	v1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/runtime"
	resourcehelper "k8s.io/component-helpers/resource"
	"k8s.io/klog/v2"
	fwk "k8s.io/kube-scheduler/framework"
)

// Name is the plugin's name in the scheduler configuration.
const Name = "LRScheduler"

// RegistryEnv names the environment variable holding the registry's
// host:port, the same address the nodes pull from (k3snix.node.registry).
const RegistryEnv = "LRSCHEDULER_REGISTRY"

// Plugin scores nodes by the paper's Eq. 4, S = ω·S_layer + S_k8s.
//
// The scheduler adds every score plugin's score times its weight, and a
// score may be at most 100 (fwk.MaxNodeScore). So Score returns
// ω·S_layer / W1, from 0 to 100, and the plugin runs with weight W1 = 2 next
// to the default plugins: weight × score is ω·S_layer, and the default
// plugins' weighted sum is S_k8s (Sec. IV-B combines the same defaults).
type Plugin struct {
	Registry *Registry

	warned sync.Map // images already logged as unknown
}

var _ fwk.ScorePlugin = (*Plugin)(nil)

// New is the plugin factory. It reads the registry address from
// RegistryEnv and polls the registry for as long as the scheduler runs.
func New(ctx context.Context, _ runtime.Object, _ fwk.Handle) (fwk.Plugin, error) {
	// host[:port] alone: a scheme or a slash would make every poll fail and
	// every name miss, so the plugin would quietly score every node 0.
	host := os.Getenv(RegistryEnv)
	if host == "" || strings.Contains(host, "/") {
		return nil, fmt.Errorf("%s: %s must be the registry's host:port, got %q", Name, RegistryEnv, host)
	}
	reg := NewRegistry(host)
	go reg.Run(ctx)
	return &Plugin{Registry: reg}, nil
}

func (p *Plugin) Name() string { return Name }

// Score returns ω·S_layer / W1 for the pod on the node (Algorithm 1).
//
// Deviation: the paper lists a node's images through each node's Docker API
// on port 2375. This reads the images the kubelet reports in the node's
// status instead, on either runtime, and maps their names to layers through
// the registry as the paper does (Sec. V-2, step 4). The kubelet reports at
// most 50 images per node by default, and sees a pulled image late: it
// lists the runtime's images every 30 s and writes a changed list into the
// node status within 10 s, so a just-pulled image counts up to about 40 s
// later than through the paper's Docker API. In a burst, pods scored in
// that window see no layers on the node that pulled first. Names are
// matched by tag, so a node holding an older image under a tag pushed again
// counts the new image's layers; the baseline images are pushed once per
// build and the registry is reset between runs (#60).
//
// S_CPU and S_STD count the pod being scheduled, as the authors' code does;
// the paper does not say. Deviation: the node's own share is what the
// scheduler holds as requested on it, assumed and pending pods included,
// where the authors' code lists the node's Running pods from the API server
// on every Score call.
//
// Only the pod's containers' images count, as in the authors' code, not
// its init containers'. Deviation: a layer two containers share counts once;
// the authors' code counts it once per container.
func (p *Plugin) Score(_ context.Context, _ fwk.CycleState, pod *v1.Pod, nodeInfo fwk.NodeInfo) (int64, *fwk.Status) {
	node := nodeInfo.Node()
	if node == nil {
		return 0, fwk.NewStatus(fwk.Error, "node not found")
	}
	held := map[string]bool{}
	for _, img := range node.Status.Images {
		for _, name := range img.Names {
			for _, l := range p.Registry.Layers(name) {
				held[l.Digest] = true
			}
		}
	}
	// The pod's layers: its containers' images, each layer once.
	containers := pod.Spec.Containers
	var layers []Layer
	seen := map[string]bool{}
	for _, c := range containers {
		for _, l := range p.Registry.Layers(c.Image) {
			if !seen[l.Digest] {
				seen[l.Digest] = true
				layers = append(layers, l)
			}
		}
	}
	if len(layers) == 0 && p.Registry.Loaded() {
		// Every node scores 0 and the default plugins alone decide, so an
		// image named with another spelling of the registry's address turns
		// the baseline into vanilla. Say so, once per image, once the
		// registry has been read.
		for _, c := range containers {
			if _, seen := p.warned.LoadOrStore(c.Image, true); !seen {
				klog.InfoS("LRScheduler: image has no known layers, so every node scores 0; is it from "+RegistryEnv+" and pushed yet?",
					"image", c.Image, "registry", p.Registry.host)
			}
		}
	}
	s, local := LayerScore(layers, held)
	req, alloc := nodeInfo.GetRequested(), nodeInfo.GetAllocatable()
	podReq := resourcehelper.PodRequests(pod, resourcehelper.PodResourcesOptions{})
	cpu := share(req.GetMilliCPU()+podReq.Cpu().MilliValue(), alloc.GetMilliCPU())
	mem := share(req.GetMemory()+podReq.Memory().Value(), alloc.GetMemory())
	// Rounded down twice, as the authors' code does.
	return int64(Weight(local, cpu, mem) * math.Trunc(s/W1)), nil
}

func (p *Plugin) ScoreExtensions() fwk.ScoreExtensions { return nil }

func share(used, capacity int64) float64 {
	if capacity <= 0 {
		return 0
	}
	return float64(used) / float64(capacity)
}
