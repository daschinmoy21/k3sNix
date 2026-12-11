package lrscheduler

import (
	"context"
	"strings"
	"testing"

	v1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/kubernetes/pkg/scheduler/framework"
)

func TestScoreWeighsTheLayerShareByTheNodesLoad(t *testing.T) {
	srv, _ := fakeRegistry(t)
	host := strings.TrimPrefix(srv.URL, "http://")
	reg := NewRegistry(host)
	if err := reg.Refresh(context.Background()); err != nil {
		t.Fatal(err)
	}
	p := &Plugin{Registry: reg}
	fine := host + "/k3snix-oci/share-a:fine"

	// A node of 4 CPUs and 4 GiB whose pods request cpu of them and 1 GiB,
	// and that holds the given images.
	node := func(cpu string, images ...string) *framework.NodeInfo {
		ni := framework.NewNodeInfo(&v1.Pod{Spec: v1.PodSpec{Containers: []v1.Container{{
			Resources: v1.ResourceRequirements{Requests: v1.ResourceList{
				v1.ResourceCPU:    resource.MustParse(cpu),
				v1.ResourceMemory: resource.MustParse("1Gi"),
			}},
		}}}})
		n := &v1.Node{Status: v1.NodeStatus{Allocatable: v1.ResourceList{
			v1.ResourceCPU:    resource.MustParse("4"),
			v1.ResourceMemory: resource.MustParse("4Gi"),
		}}}
		if len(images) > 0 {
			// The kubelet lists an image under its tags and its digest.
			n.Status.Images = []v1.ContainerImage{{Names: append(images, host+"/k3snix-oci/share-a@sha256:ff")}}
		}
		ni.SetNode(n)
		return ni
	}
	pod := &v1.Pod{Spec: v1.PodSpec{Containers: []v1.Container{{Image: fine}}}}

	for _, c := range []struct {
		name string
		node *framework.NodeInfo
		want int64
	}{
		// S_layer 100, ω1: ω·S_layer = 200, returned as 100 for weight W1.
		{"light node holding the image", node("1", fine), 100},
		// S_layer 100, ω2 (S_CPU 0.75 ≥ h_CPU): 50, returned as 25.
		{"busy node holding the image", node("3", fine), 25},
		// Holds the coarse image, whose single layer the fine one lacks.
		{"light node holding other layers", node("1", host+"/k3snix-oci/share-a:coarse"), 0},
		{"light node holding nothing", node("1"), 0},
	} {
		got, st := p.Score(context.Background(), nil, pod, c.node)
		if !st.IsSuccess() || got != c.want {
			t.Errorf("%s: Score = %d, %v; want %d", c.name, got, st, c.want)
		}
	}

	// The pod's own request counts: 2 of 4 CPUs are requested, and the pod
	// asks for 1 more, so S_CPU is 0.75 and ω is ω2. Without it, S_CPU
	// would be 0.5 and the score 100.
	bigPod := &v1.Pod{Spec: v1.PodSpec{Containers: []v1.Container{{
		Image: fine,
		Resources: v1.ResourceRequirements{Requests: v1.ResourceList{
			v1.ResourceCPU: resource.MustParse("1"),
		}},
	}}}}
	if got, st := p.Score(context.Background(), nil, bigPod, node("2", fine)); !st.IsSuccess() || got != 25 {
		t.Errorf("pod's own request: Score = %d, %v; want 25", got, st)
	}

	// Only the containers' images count, as in the authors' code.
	initPod := &v1.Pod{Spec: v1.PodSpec{
		InitContainers: []v1.Container{{Image: fine}},
		Containers:     []v1.Container{{Image: "docker.io/library/busybox:1"}},
	}}
	if got, st := p.Score(context.Background(), nil, initPod, node("1", fine)); !st.IsSuccess() || got != 0 {
		t.Errorf("init container's image: Score = %d, %v; want 0", got, st)
	}
}

func TestNewRejectsARegistryThatIsNotHostPort(t *testing.T) {
	for _, bad := range []string{"", "http://10.0.0.10:5000", "10.0.0.10:5000/"} {
		t.Setenv(RegistryEnv, bad)
		if _, err := New(context.Background(), nil, nil); err == nil {
			t.Errorf("New with %s=%q: no error, want one", RegistryEnv, bad)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	t.Setenv(RegistryEnv, "10.0.0.10:5000")
	if _, err := New(ctx, nil, nil); err != nil {
		t.Errorf("New with %s=10.0.0.10:5000: %v", RegistryEnv, err)
	}
}
