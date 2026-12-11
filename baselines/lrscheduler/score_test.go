package lrscheduler

import "testing"

func TestLayerScoreIsTheShareOfImageBytesTheNodeHolds(t *testing.T) {
	image := []Layer{{"sha256:a", 10}, {"sha256:b", 30}, {"sha256:c", 60}}
	node := map[string]bool{"sha256:b": true, "sha256:c": true, "sha256:z": true}

	s, local := LayerScore(image, node)
	if s != 90 || local != 90 {
		t.Fatalf("LayerScore = %v, %v; want 90, 90 (paper Eqs. 2-3)", s, local)
	}
}

func TestWeightIsHighOnlyForALightBalancedNodeHoldingEnoughBytes(t *testing.T) {
	for _, c := range []struct {
		name     string
		local    int64
		cpu, mem float64
		want     float64
	}{
		{"light, balanced, 20 MiB held", 20 * MiB, 0.3, 0.5, 2},
		{"exactly h_size held", 10 * MiB, 0.3, 0.5, 0.5},
		// The authors' code rounds the held MiB down before comparing.
		{"10.9 MiB held", 10*MiB + 9*MiB/10, 0.3, 0.5, 0.5},
		{"11 MiB held", 11 * MiB, 0.3, 0.5, 2},
		{"CPU at h_CPU", 20 * MiB, 0.6, 0.6, 0.5},
		{"CPU and memory 0.4 apart", 20 * MiB, 0.1, 0.5, 0.5},
		{"nothing requested yet", 20 * MiB, 0, 0, 2},
	} {
		if got := Weight(c.local, c.cpu, c.mem); got != c.want {
			t.Errorf("%s: Weight = %v, want %v (paper Eq. 13, Algorithm 1)", c.name, got, c.want)
		}
	}
}

func TestLayerScoreOfAnUnknownImageIsZero(t *testing.T) {
	if s, local := LayerScore(nil, map[string]bool{"sha256:a": true}); s != 0 || local != 0 {
		t.Fatalf("LayerScore(nil) = %v, %v; want 0, 0", s, local)
	}
}
