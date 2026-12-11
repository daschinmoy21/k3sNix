// Package lrscheduler reimplements LRScheduler (arXiv 2506.03694, MSN 2024)
// as a kube-scheduler Score plugin, the layer-aware baseline of
// docs/evaluation.md. No source code is published; equation numbers below
// are the paper's. Deviations from the paper are marked "Deviation:".
package lrscheduler

import "math"

// The paper's settings (Sec. VI-A).
const (
	W1 = 2.0
	W2 = 0.5
	// Deviation: the paper gives h_size = 10 without a unit; its results
	// report sizes in MB, so it is read as 10 MB.
	HSize = 10 * 1000 * 1000
	HCPU  = 0.6
	HSTD  = 0.16
)

// Weight returns ω (Algorithm 1, lines 7-12) for a node holding local bytes
// of the image, with cpu and mem the shares of its CPU and memory that its
// pods request. ω is W1 only when S_Weight (Eq. 13) is 1: the node holds
// more than h_size, S_CPU (Eq. 12) is below h_CPU and S_STD (Eq. 11) below
// h_STD.
func Weight(local int64, cpu, mem float64) float64 {
	std := math.Abs(cpu-mem) / 2
	if local > HSize && cpu < HCPU && std < HSTD {
		return W1
	}
	return W2
}

// Layer is one image layer as the registry describes it.
type Layer struct {
	Digest string
	// Size is the blob size in the manifest, that is the compressed size.
	// Deviation: the paper does not say whether d_l is compressed.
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
