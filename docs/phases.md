# Phase Roadmap — What We Build in Each Phase

The project runs in two phases: Phase 1 is the data plane, and Phase 2 is
everything else (scheduling, delta fetch, runtime and benchmark), the deck's
former Phases 2 and 3 merged. Boxes keep the deck's numbering. This document
lists the build items per phase, the exit criteria, and how the phases map to
the execution phases in [spec.md](./spec.md#8-execution-phases). Phase 1 has its own detailed plan in
[phase1.md](./phase1.md).

## Phase 0 prerequisite — feasibility gate

One item from spec.md must be settled before or during Phase 1, because Phases 2
depends on it: nix-snapshotter running a real pod rootfs on a multi-node
K3s cluster. The flake already wires the module, but nobody has proven it end to
end. Treat it as an early, time-boxed spike that can run in parallel with
Phase 1. It no longer gates the project: the host-store design in
[evaluation.md](./evaluation.md) is the preferred delivery leg, and a failed
spike only drops the optional `k3snix-snapshotter` arm.

## Phase 1 — data plane: closure analysis and cache inventory

Build items:

- [x] Pinned flake builds the workload closures and emits path-info manifests
      with path, narSize, narHash, and references
- [x] Content-derived closure IDs (a fingerprint over the path list plus sizes)
      and the catalog that maps IDs to manifests
- [x] Go parser for nix path-info JSON and the project format, plus diff and
      missing computations
- [x] Node agent inventory: TTL-refreshed have-set over `/nix/store`, the
      missing-bytes API, and nothing sent to the API server
- [x] Node agent peer serving: nix-cache-info, narinfo, and NAR endpoints;
      complete NARs only; coalesced dumps; `nix-store --dump` with a pure-Go
      fallback
- [x] Controlled LAN origin cache, preloaded and instrumented, with live origin
      counters
- [x] Three workload families with measured deltas: the churn ladder v1 to v4, a
      glibc-sharing pair, and an unrelated negative control
- [x] Smoke e2e on three k3d nodes seeded warm, mid, and cold

Exit criteria are the acceptance checklist in [phase1.md](./phase1.md). Exit
demo: every node answers missing_bytes correctly for its state and a peer serves
a hash-verifiable NAR, with no scheduling code in the tree.

Status: complete. Results and the deliberate deviations from the plan are in
[phase1.md](./phase1.md#status-and-results). The Phase 0 snapshotter spike
above is still open.

## Phase 2 — scheduling, delta fetch, runtime and benchmark

Box 3, cache-aware scheduling. Build items:

- [x] Extender binary implementing the kube-scheduler extender verbs: filter as
      a pass-through, and prioritize rescoring feasible nodes 0 to 10 from
      missing NAR bytes
- [x] Hand-rolled extender JSON types so the Go module keeps zero k8s
      dependencies
- [x] A second kube-scheduler Deployment with a KubeSchedulerConfiguration
      profile named k3snix, the extender URL, weight, timeout, and RBAC; pods
      opt in with `schedulerName: k3snix`
- [x] Fallback semantics: an agent timeout, error or unusable reply scores
      the node as cold (0 under held share) and never blocks the queue, and extender failure leaves default scheduling
- [x] Score and decision-latency traces logged per scheduling cycle
- [x] Resource fit stays in the loop so cache attraction does not overload the
      warm node
- [x] Anti-heating: the score is byte-aware and load-aware, so replicas of
      one workload do not pile onto the warm node (#68)

A node scores `round(10 × (1 − missing ÷ max(closure, scale)) × load factor)`.
For a closure of at least `-scale-bytes` (256 MiB by default) the base is the
held share, so a node missing a 2.4% upgrade delta still scores 10. Below it
a node loses only the bytes it misses against the scale: a cold node missing
5 MiB scores 10, one missing 200 MiB scores 2, and a small closure leaves the
spreading plugins to decide. The load factor follows LRScheduler's dynamic
weight: it is `-loaded-factor` (0.25) when the node's CPU use is at least
`-high-cpu` (0.6) or the spread of CPU use across the candidates is at least
`-high-spread` (0.16, at most 0.5, the largest spread of values in
[0, 1]), and 1 otherwise. Only CPU use sets the factor;
memory use is reported and traced but not scored. Agents sample CPU and memory use from
`/proc` and report them in `missing_bytes` replies; a node that reports none
counts as unloaded. The scale and factor are starting points, to be tuned
from the Week 5 runs. A burst arrives before any CPU sample rises, so the
load factor alone let six replicas pile onto the warm node in the VM
cluster; a node ranked top for a closure in the last `-recent-window` (10 s)
now scores as cold for it, and the trace marks it `recent` (#63).
`deploy/30-extender.yaml` runs `-scale-bytes=0` (held share for every
closure, #101), so there replicas of a small closure are kept off a hot node
by the load factor and by that recent window, not by the byte scale.

A pod's closure comes from the catalog by its `k3snix.io/root` annotation.
The k3d smoke checks the placement against the extender's trace, the
fallback with the extender scaled to zero, and that replicas of one pod pile
onto the warm node under held-share scoring but spread under the default
scale.

Box 4, delta fetch and lazy mount. Build items:

- [x] Agent fetch path: resolve the missing set, then try peers first and the
      origin second
- [x] NAR downloads verified against the narinfo hash before they become
      visible; a partial NAR is never published
- [x] Concurrent fetches of one path coalesce into a single transfer
- [x] Fetch-side counters completed: origin bytes and requests, peer bytes,
      local hits, and predicted versus actually fetched missing bytes
- [x] Materialization lands paths in `/nix/store` so the runtime (box 5) can
      mount them

`POST /v1/fetch` takes a catalog closure by id, label or root. NARs are
checked against the catalog's narHash and narSize, which is stricter than the
narinfo: a peer is never trusted, and a peer serving wrong bytes is skipped
for the next source. `-materialize=dir` unpacks into the agent's store
directory through a dot-named temp path and a rename; `-materialize=nix`
imports through the nix daemon with `nix copy` from a staged one-path cache.
Peers come from `-peers` and from the headless `k3snix-agent-peers` Service
(`-peers-dns`).

Exit criteria for boxes 3 and 4:

- [x] On a constructed skew, a pod with `schedulerName: k3snix` binds to the
      warm node, and the decision is explained by logged scores
- [ ] A scheduled node ends the run holding the closure, having fetched only the
      missing NARs, peers before origin, proven by counters and a store diff
- [x] The spec.md section 7 gates that touch these components pass: coalescing,
      no partial NAR visibility, and default scheduling on extender failure

Box 5, runtime. The host store is the preferred design and nix-snapshotter an
optional comparison run; see [evaluation.md](./evaluation.md). Build items:

- [x] Host-store delivery: pods run from a read-only host `/nix/store`, an
      init container has the agent fetch missing paths, and the agent holds a
      GC root per pod
- [x] Works on both K3s runtimes: containerd and docker (`--docker`)
- [ ] Optional: nix-snapshotter live on K3s through the k3s-with-snapshotter
      module (the Phase 0 spike made real), pod rootfs assembled from store
      paths with no image copy
- [x] Pod writes never mutate `/nix/store`, and removing a pod never deletes
      paths another pod requires
- [x] LRScheduler reimplemented as a Score plugin in `baselines/lrscheduler/`

The workload template is `deploy/examples/hello-hoststore.yaml`. The init
container posts `{"root", "pod_uid"}` to the node agent's `/v1/fetch`; after
the fetch the agent links `-gcroots-dir/<pod uid>` to the closure root and
removes the link once the pod's directory leaves `-kubelet-pods-dir`. On a
`-materialize=dir` store `POST /v1/gc` deletes every catalog path no root
needs. While a fetch runs it answers 503 with `Retry-After` rather than wait
and stall the fetches behind it (#94), so under steady fetch load a GC can be
refused again and again: a caller that loops should retry after the given
delay and give up after a bound, or collect between runs. On a Nix node the
roots sit under `/nix/var/nix/gcroots` and `nix-collect-garbage` honours
them. A fetch first realises the paths the node
already has, which registers them as temporary roots, so a collection that is
already running keeps them too, and any it deleted first are fetched again
(#81). The k3d smoke covers containerd; the VM
tests `nix build .#tests.hoststore-docker` and `.#tests.hoststore-containerd`
run the same hello and coreutils pods on a `nixosModules.node` K3s server with
each runtime, and check the read-only store and the GC roots on both.

On Nix nodes the agent runs from `k3snix:nix` (`.#imageNix`), which ships
`nix`, with `deploy/nix-node/10-agent-daemonset.yaml`. It mounts the host
store read-only at `/host/nix/store` (`-nix-store-dir=/nix/store`) and the
host nix-daemon socket, so fetched paths are imported with their references
registered, and pod roots live in `/nix/var/nix/gcroots/k3snix`. The NixOS
VM test `nix build .#tests.agent-nix` checks this on a real Nix store.

Box 6, benchmark. Build items:

- [x] Harness with adapters for B0 through B5 (arms in
      [evaluation.md](./evaluation.md#arms)); one command per backend
      (`hack/harness.py`; B5s waits for #55)
- [ ] OCI bytes per pod from the registry, and the cluster metrics, in the
      harness's result files (#64)
- [x] Store procedures as scripts, not prose: cold node, warm node, skew
      constructed from a real v1 deploy, and per-run store snapshots published
      (`k3snix-store-state`, nix/store-state.nix)
- [ ] Metrics per spec.md section 6.5: origin and peer bytes, local hits,
      predicted versus fetched missing bytes, time-to-ready p50, p95, and p99,
      schedule latency, warm-node CPU, cache-hit ratio, and disk bytes in
      `/nix/store` versus the containerd content store
- [x] Deterministic traces: version churn, cross-application sharing, unrelated
      closures, and a pod burst (`hack/trace.py`)
- [x] Result schema and table generator with dispersion across repeats
      (`hack/results.py`)
- [x] Randomized backend order and repeated runs (#59)
- [ ] netcup and gcp clusters provisioned by script, with RTT and bandwidth
      measured (`hack/provision.py`, #62; gcp done 2026-12-23, 0.302 ms
      median RTT and 9.4 Gbit/s lowest between four n2-standard-4 nodes;
      netcup not yet run)
- [ ] Crossover sweeps against B2 and B4 that name the region where store-path
      scoring wins and the region where it does not

Exit criteria for boxes 5 and 6, which close Phase 2:

- [ ] Every backend produces a results-table row from one command on a pinned
      cluster
- [x] All correctness gates of spec.md section 7 pass (record in
      [evaluation.md](./evaluation.md#correctness-gates), #63)
- [ ] The report contains crossover charts explained from byte counters rather
      than a single speedup percentage

## How the deck phases map to spec.md execution phases

| Project phase | spec.md phases | Notes |
|---|---|---|
| Phase 1 | Phase 2 (agent, serving half) plus the closure work | fetch path deliberately excluded |
| Phase 2 | Phase 3 (extender), the fetch half of spec Phase 2, Phase 0 gate, Phase 1 harness, Phase 4 crossover | B2's layer scorer belongs here too |

spec.md numbers its phases differently; the report and the review use the
two project phases above.

## Sequencing notes

- Phase 2 needs Phase 1's catalog and serving; do not start scoring before
  serving exists.
- The B2 baseline and the harness are the long poles; start them alongside
  boxes 3 and 4, because spec.md forbids a results chapter without B2.
- The snapshotter spike runs in parallel with Phase 1 and blocks only the
  optional `k3snix-snapshotter` arm.
