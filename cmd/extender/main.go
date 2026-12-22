package main

import (
	"flag"
	"log"
	"net/http"
	"time"

	"k3snix/internal/closure"
	"k3snix/internal/extender"
)

func main() {
	var (
		listen   = flag.String("listen", ":9870", "http listen address")
		catalog  = flag.String("catalog", "", "directory of closure JSON files")
		agentURL = flag.String("agent-url", "http://{ip}:9860", "node agent base URL; {ip} is the node's InternalIP, {node} its name")
		timeout  = flag.Duration("agent-timeout", 500*time.Millisecond, "bound on one agent missing_bytes call; a slower node scores 0")
		scale    = flag.Uint64("scale-bytes", extender.DefaultScaleBytes, "score is 10 × (1 − missing ÷ max(closure size, scale-bytes)), times -loaded-factor on a loaded node; 0 scores the held share")
		highCPU  = flag.Float64("high-cpu", extender.DefaultHighCPU, "CPU use at which a node's score is scaled by -loaded-factor (LRScheduler h_CPU)")
		highStd  = flag.Float64("high-spread", extender.DefaultHighSpread, "std dev of CPU use across nodes at which every score is scaled by -loaded-factor (LRScheduler h_STD)")
		loaded   = flag.Float64("loaded-factor", extender.DefaultLoadedFactor, "score multiplier for a loaded node or an unbalanced cluster")
	)
	recent := flag.Duration("recent-window", extender.DefaultRecentWindow, "a node ranked top for a closure scores as cold for it this long, so a burst spreads; 0 turns it off")
	flag.Parse()
	if *catalog == "" {
		log.Fatal("-catalog is required")
	}
	// Written so NaN fails too. A threshold of 0 would mark every node loaded.
	if !(*loaded >= 0 && *loaded <= 1) {
		log.Fatalf("-loaded-factor %v: want a value in [0, 1]", *loaded)
	}
	if !(*highCPU > 0 && *highCPU <= 1) {
		log.Fatalf("-high-cpu %v: want a value in (0, 1]", *highCPU)
	}
	// The std dev of values in [0, 1] is at most 0.5, so a larger threshold
	// would silently never fire.
	if !(*highStd > 0 && *highStd <= 0.5) {
		log.Fatalf("-high-spread %v: want a value in (0, 0.5]", *highStd)
	}
	cat, err := closure.LoadCatalog(*catalog)
	if err != nil {
		log.Fatalf("catalog %s: %v", *catalog, err)
	}
	s := extender.New(cat)
	s.AgentURL = *agentURL
	s.AgentTimeout = *timeout
	s.ScaleBytes = *scale
	s.HighCPU, s.HighSpread, s.LoadedFactor = *highCPU, *highStd, *loaded
	s.RecentWindow = *recent
	srv := &http.Server{
		Addr:              *listen,
		Handler:           s.Handler(),
		ReadHeaderTimeout: 5 * time.Second,
	}
	log.Printf("k3snix-extender listening on %s, catalog %s, agents %s", *listen, *catalog, *agentURL)
	log.Fatal(srv.ListenAndServe())
}
