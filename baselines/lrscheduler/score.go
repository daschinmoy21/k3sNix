// Package lrscheduler reimplements LRScheduler (arXiv 2506.03694, MSN 2024)
// as a kube-scheduler Score plugin, the layer-aware baseline of
// docs/evaluation.md. The authors' code (github.com/pwtttttt/Layer-Scheduler,
// Kubernetes 1.23, Docker only) has no license, so none of it is copied; it
// is followed wherever the paper leaves a detail open, and cited below as
// "the authors' code". Equation numbers are the paper's. Deviations from the
// paper and the authors' code are marked "Deviation:".
package lrscheduler

import "math"

// The paper's settings (Sec. VI-A).
const (
	W1 = 2.0
	W2 = 0.5
	// HSize is h_size in MiB. The paper gives no unit; the authors' code
	// compares the held bytes in whole MiB, rounded down, so a node must
	// hold at least 11 MiB.
	HSize = 10
	MiB   = 1 << 20
	HCPU  = 0.6
	HSTD  = 0.16
)

// Weight returns ω (Algorithm 1, lines 7-12) for a node holding local bytes
// of the image, with cpu and mem the shares of its CPU and memory that its
// pods and the pod being scheduled request. ω is W1 only when S_Weight (Eq. 13) is 1: the node holds
// more than h_size, S_CPU (Eq. 12) is below h_CPU and S_STD (Eq. 11) below
// h_STD.
func Weight(local int64, cpu, mem float64) float64 {
	std := math.Abs(cpu-mem) / 2
	if local/MiB > HSize && cpu < HCPU && std < HSTD {
		return W1
	}
	return W2
}

// Layer is one image layer as the registry describes it.
type Layer struct {
	Digest string
	// Size is the blob size in the manifest, that is the compressed size.
	// The paper does not say whether d_l is compressed; the authors' code
	// uses the manifest's sizes too.
	Size int64
}

// LayerScore returns S_layer (Eq. 3), the share of the image's bytes whose
// layers the node holds, from 0 to 100, and D (Eq. 2), those bytes.
func LayerScore(image []Layer, node map[string]bool) (score float64, local int64) {
	var total int64
	for _, l := range image {
		total += l.Size
		if node[l.Digest] {
			local += l.Size
		}
	}
	// Deviation: the paper leaves an image of no known bytes undefined.
	if total == 0 {
		return 0, 0
	}
	return float64(local) / float64(total) * 100, local
}
