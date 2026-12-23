# k3snix Specification

This is the project specification: what k3snix claims, what it is compared
against, how it is measured, and what must hold before any number is
reported. The other docs refine it. [phases.md](./phases.md) gives the build
plan, [evaluation.md](./evaluation.md) the arms and clusters in detail, and
[workloads.md](./workloads.md) the closures.

Earlier docs cited `spec.md` as living in the report repository. It was never
committed there or here, so this file is the canonical copy. Its section
numbers keep the ones those docs already cite: §5 baselines, §6.5 metrics,
§7 correctness gates, and execution phases 0 to 4 in §8.

## 1. Problem and claim

Every scheduler and distribution system in the related work (LRScheduler,
DEPSCHED, the P2P and lazy-pull systems) caches, scores and moves an OCI
**layer** or a whole image. Two applications built from the same packages
often share no layers, and a one-package upgrade can invalidate a whole layer.

k3snix uses the **Nix store path** as the unit instead. Paths are
content-addressed, immutable and carry their references, so:

- a node's missing bytes for a workload can be computed exactly, from the
  closure's manifest and the node's store;
- an upgrade costs only the paths that changed; and
- a path can come from any node that holds it, verified against its NAR hash.

**Claim.** Placing pods on the node with the fewest missing NAR bytes, after
normal resource filtering, and fetching those bytes from peers before a LAN
origin, starts pods faster and moves fewer bytes than vanilla K3s and than a
layer-aware scheduler, in a region of the workload space that the evaluation
names. Outside that region it ties or loses, and the report says where.

**Secondary question.** Does k3snix need nix-snapshotter, or does a read-only
host store do as well? The preferred answer is the host store (§5, B5s).

## 2. Scope

In scope:

- K3s clusters of one server and at least three workers, x86-64, NixOS nodes
- Workloads that are Nix closures built from a pinned flake
- Both K3s runtimes: containerd, and Docker through `--docker`
- A per-node agent, a scheduler extender, a LAN origin cache and host-store
  delivery

Out of scope:

- Building software on cluster nodes: every path is prebuilt and served
- Multi-tenant isolation beyond a read-only host store (a per-pod CSI mount
  is a stretch goal)
- WAN distribution, registries outside the cluster, multi-arch images
- Changes to containerd, the kubelet or kube-scheduler itself

## 3. System

| Component | Binary | Role |
|---|---|---|
| Catalog | `nix/closures.nix` | Maps a closure ID to its manifest. The ID is a fingerprint over the path list plus sizes, never a pod annotation. |
| Node agent | `cmd/agent` (DaemonSet) | Keeps the node's have-set, answers missing bytes, serves NARs to peers, fetches missing paths, holds GC roots per pod |
| Origin | `cmd/agent -catalog-only` | LAN binary cache preloaded with the pinned closures, signed narinfo, counted |
| Extender | `cmd/extender` | kube-scheduler extender: pass-through filter, prioritize scores feasible nodes 0 to 10 |
| Scheduler | `deploy/31-scheduler.yaml` | Second kube-scheduler with a `k3snix` profile. Pods opt in with `schedulerName: k3snix`. |
| Delivery | `deploy/examples/hello-hoststore.yaml` | An init container fetches through the agent; the app runs from the host `/nix/store`, mounted read-only |

## 4. Interfaces and rules

### 4.1 Catalog and manifests

A manifest lists, for every path of the closure: `path`, `narSize`, `narHash`
and `references`, plus the closure's `root`. `nix/closures.nix` builds the
manifests from `exportReferencesGraph` on the pinned flake. A pod names its software with the
`k3snix.io/root` annotation. The extender resolves it through the catalog.

### 4.2 Agent

- `POST /v1/missing_bytes`: for a catalog closure, it returns the missing
  paths and bytes, the totals, and the node's CPU and memory use. The have-set
  is TTL-refreshed from the local store and never sent to the API server.
- `/nix-cache-info`, `<hash>.narinfo`, `nar/<hash>.nar`: the Nix binary-cache
  protocol for peers. Only complete NARs are served. A narinfo for a path the
  catalog does not describe needs `nix-store`; without it (e.g. a
  `-materialize=dir` agent image without Nix) the answer is 500, not empty
  `References`. Catalog paths and `-catalog-only` agents are unaffected.
- `POST /v1/fetch {root|id|label, pod_uid}`: installs the missing paths,
  trying peers first and the origin second. A NAR is checked against the
  catalog's `narHash` and `narSize` before it becomes a store path. A peer
  that serves wrong bytes is skipped for the next source. Afterwards the
  agent roots the closure for `pod_uid`.
- GC roots: one per pod, removed when the pod's directory leaves the kubelet's
  pods directory. Paths already present are realised as temporary roots
  before they are counted (#81).

### 4.3 Score

```
score = round(10 × (1 − missing ÷ max(closure, scale)) × load)
```

- `scale` is `-scale-bytes`, 256 MiB by default. At or above it, the score is
  the held share. Below it, a node loses only the bytes it misses against the
  scale. `deploy/30-extender.yaml` runs `-scale-bytes=0`, held share for every
  closure: the flag's default barely separates nodes for closures well under
  it, which is every bench workload, so the reported runs use held share and
  one comparison run uses the default (#101).
- `missing` and `closure` are uncompressed NAR bytes, although the packages
  can travel as gzip. Compressed sizes are known when a catalog is built
  (`k3snix-bench nar-gzip`), so using them would cost a scheduling request
  nothing, but on the bench workloads they order no nodes differently: over the
  23 distinct pairs of nodes that hold up to three of the other closures,
  neither the missing bytes nor the score reverses one
  (`hack/score_sizes.py`, #125). One of the 20 node scores changes: curl on a
  node that holds nginx-next gets 5 instead of 6, which is 150 instead of 180
  points at the extender's weight of 3, so a placement could differ only where
  the other plugins' scores are that close. NAR sizes are also what the catalog already
  verifies. The bench set is small and its real closures all compress to about
  36%, so run the script again if a workload mixes packages that compress very
  differently.
- `load` is `-loaded-factor` (0.25) when the node's CPU use is at least
  `-high-cpu` (0.6), or when the spread of CPU use across the candidates is at
  least `-high-spread` (0.16, at most 0.5). Otherwise it is 1. This is
  modelled on LRScheduler's dynamic weight, so the arms are compared on
  placement rules, not load-aware against load-blind. It is not the same rule:
  `-high-spread` is the spread of CPU use across the candidate nodes, while
  LRScheduler's h_STD is one node's CPU/memory imbalance, `|cpu − mem| / 2`
  (Eq. 11). Only CPU use is scored.
- A node the extender ranked top for a closure in the last `-recent-window`
  (10 s) scores as cold for that closure, so a burst's later replicas are left
  to the balance plugins. The load factor alone cannot do this: a burst lands
  before any CPU sample rises (#63). The trade-off: within the window a later
  replica goes where the balance plugins send it, usually a node that fetches
  the whole closure, which costs most for a large closure. The extender sees
  scores, not bindings, so it marks every node tied for the top score,
  including any the scheduler then passes over; such a node is damped for at
  most one window without having received a pod.
- If an agent times out, errors or sends an unusable reply, its node scores as
  cold. If the extender itself fails, default scheduling decides.
- The scale and factors are starting points, tuned from the §6 runs and then
  frozen before the reported runs.

## 5. Baselines

Every arm runs the same software: the closures of §6.2. The OCI arms run them
as images built from those same closures, in two granularities:

- **coarse:** one layer, like a typical Dockerfile build;
- **fine:** about one layer per store path (`dockerTools.buildLayeredImage`).

| B | Arm | Scheduler | Delivery | Runtimes |
|---|---|---|---|---|
| B0 | `vanilla`, coarse | default kube-scheduler (includes `ImageLocality`) | single-layer OCI images from the in-cluster registry | containerd, docker |
| B1 | `vanilla`, fine | default kube-scheduler | layered OCI images | containerd, docker |
| B2 | `lrscheduler` | LRScheduler, reimplemented as a Score plugin (`baselines/lrscheduler/`) | OCI images, coarse and fine | containerd, docker |
| B3 | `lrscheduler-p2p` | LRScheduler | OCI images, coarse and fine, layers shared between nodes through K3s's embedded registry mirror | containerd |
| B4 | `default-hoststore` | default kube-scheduler | host store, peers then origin | containerd, docker |
| B5 | `k3snix` | k3snix extender | host store, peers then origin | containerd, docker |
| B5s | `k3snix-snapshotter` (optional) | k3snix extender | nix-snapshotter rootfs from store paths | containerd |

These are the baselines named in objective 4 of the report:

- the stock `ImageLocality` score (B0, B1);
- layered OCI with layer-aware scoring (B2);
- layered OCI with peer distribution (B3); and
- Nix delivery with default scheduling (B4).

Rules:

- **Attribution.** B5 against B4 is the gain from placement. B4 against B0/B1
  is the gain from delivery. A result that skips B4 cannot attribute a win.
- **B2 is required.** No results chapter is written without B2. It is the
  strongest published layer-aware baseline, and beating only the default
  scheduler shows nothing new.
- **Granularity is reported.** B2 and B3 also run at both granularities, and
  every B2 or B3 row names which.
- **B3 needs a cluster of its own.** The embedded registry mirror is on for
  the whole cluster once the server enables it, so B0 to B2 would share
  layers too. B3 runs on nodes provisioned with its arm, apart from the
  others (#88).
- **Runtimes are not mixed.** Arms are compared on the same runtime only. B3
  and B5s have no docker row.
- **B5s decision rule.** If B5 matches B5s within run-to-run dispersion on
  time-to-ready and bytes moved, the host store is the recommended design. If
  the Phase 0 spike fails within its time box, B5s is dropped and the report
  says why.

LRScheduler follows the paper (arXiv 2506.03694): `S = ω · S_layer + S_k8s`,
with ω1 = 2, ω2 = 0.5, h_size = 10, h_CPU = 0.6, h_STD = 0.16. Where the paper
is silent, it follows the authors' code. Every deviation is listed in
[evaluation.md](./evaluation.md#lrscheduler-baseline) and marked in the code.

## 6. Evaluation protocol

### 6.1 Clusters

| Cluster | Use |
|---|---|
| `local` (NixOS VMs, and k3d for smoke tests) | correctness only; no timings are reported |
| `netcup` (VPS nodes over WireGuard) | commodity numbers, limited bandwidth |
| `gcp` (n2 VMs, one zone, internal IPs) | clean numbers and the bandwidth sweep |

- Every node runs `nixosModules.node`, one variant per arm and runtime. Only
  hardware and network settings differ between clusters.
- Each cluster has one server and at least three workers.
- The agent, origin and registry listen on the private network only.
- No spot VMs for measured runs. GCP clusters are created by script and
  deleted after each session.
- Image GC, disk eviction and automatic Nix GC are off. Stores are reset
  between runs, never collected during one.

### 6.2 Workloads

- **CI fixtures** (`nix/workloads.nix`): the churn ladder v1 to v4 (1 to 5%
  byte steps), a glibc-sharing pair (`hello`, `coreutils`) and an unrelated
  pair as the negative control.
- **Bench workloads** (`nix/workloads-bench.nix`): nginx at three pinned
  nixpkgs commits (a full rebuild, then a one-package bump), curl, redis, and
  an incompressible `dense` pair.
- On NixOS nodes the workload's bulk must not already be in the node's system
  closure. If it is, every node scores 10 and placement cannot be measured.

### 6.3 Scenarios and store states

Each scenario starts from a scripted store state, never a hand-prepared one:

- **cold:** no workload paths on any node;
- **warm:** one node holds the closure;
- **skew:** built from a real deploy of v1, then v2 is scheduled
  (version churn; with the bench workloads, `nginx-old`, then `nginx-prev`
  and `nginx-next`);
- **sharing:** one node holds a closure that shares libraries with the next
  one (bench: `nginx-next`, then `curl-next` and `redis-next`; CI fixtures:
  `share-a`, then `share-b`);
- **unrelated:** the negative control; no arm should gain;
- **dense:** the incompressible control, `dense-v1` then `dense-v2` from the
  skew state;
- **burst:** N replicas at once, which checks that replicas spread instead of
  heating one node.

`hack/trace.py` holds the exact labels per scenario, and
[evaluation.md](evaluation.md) lists them. Measured runs use the bench
workloads; the CI fixtures are for smoke tests only (§6.2).

Node stores, runtime image stores and the registry are reset to the starting
state before every run. A snapshot of each node's store is published with the
run.

### 6.4 Run procedure

- One command per arm runs one scenario on one cluster and writes one result
  file (#59).
- Arm order is randomised per repetition. Each cell runs at least 5 times, and
  dispersion is reported with the median.
- The `gcp` bandwidth sweep shapes inter-node links with `tc` from 0 to
  30 Mbps (the paper's range), on the churn and sharing scenarios.
- Traces are deterministic: the same seed produces the same pod sequence.
  Repetition R of a campaign seeded N uses seed N*1000+R, shared by every
  arm within it, so repetitions vary the trace as well as the cluster.

### 6.5 Metrics

Per pod:

- time to ready, as p50, p95 and p99 per run;
- scheduling latency per decision;
- bytes from origin or registry, bytes from peers, and local hits;
- download time.

Per run and cluster:

- predicted against actually fetched missing bytes (B4, B5);
- cache-hit ratio;
- CPU on the warmest node, and resource balance (standard deviation of node
  utilisation, as in the LRScheduler paper);
- disk bytes in `/nix/store` against the runtime's image store.

Every result records the cluster, node specs, measured RTT and bandwidth
between nodes, runtime, arm, B number, granularity, scenario, repetition, seed
and git commit. Byte counts come from agent, origin and registry counters, not
estimates.

### 6.6 Reporting

- Results are crossover charts against B2 and B4. They name the region (delta
  size, sharing, bandwidth, granularity) where store-path scoring wins, and
  where it ties or loses.
- Every claimed gain is explained from byte counters. No single headline
  speedup percentage.
- Every table is generated from result files by script.

## 7. Correctness gates

No timing from an arm is reported until every gate below passes on that arm
and runtime on the `local` cluster. A gate failure is a bug, not a data point.

1. **Integrity.** Every NAR that becomes a store path matches the catalog's
   `narHash` and `narSize`. A peer serving wrong bytes is skipped, never
   trusted.
2. **No partial visibility.** A store path or a served NAR is either complete
   or absent. Fetches go through a temp path and a rename, or through the
   daemon import.
3. **Coalescing.** Concurrent dumps or fetches of one path make one transfer.
4. **Peers before origin.** A path held by a reachable peer is never fetched
   from the origin. Counters show this.
5. **Delta only.** A fetch moves exactly the missing paths: fetched bytes
   equal predicted missing bytes, and a store diff after the run shows the
   full closure.
6. **Read-only store.** Pod writes never change `/nix/store`.
7. **GC safety.** Removing a pod never deletes a path another pod needs, and
   a GC that is already running keeps the paths a fetch is counting.
8. **Fallback.** An agent timeout or error scores the node as cold. An
   extender failure leaves default scheduling. Neither blocks the queue.
9. **Resource fit.** Cache attraction never places a pod that the default
   filters reject, and a burst does not pile onto the warm node.
10. **Same software.** Every arm runs the same closures. The OCI images are
    built from the catalog's paths and hold nothing else except the shared
    customisation layer.
11. **Placement explained.** Every k3snix decision can be reproduced from the
    extender's logged scores.

## 8. Execution phases

The spec's phases are ordered by dependency. The project's two delivery
phases group them as [phases.md](./phases.md) shows.

| Phase | Content | Exit |
|---|---|---|
| 0 | Feasibility gate: nix-snapshotter runs a real pod rootfs on multi-node K3s, time-boxed | pass, or B5s dropped with the reason recorded |
| 1 | Harness: one command per arm, scripted store states, result schema, table generator (#59, #60, #61) | every arm produces a results row on `local` |
| 2 | Agent: inventory and serving, then fetch, roots and host-store delivery | gates 1 to 7 pass |
| 3 | Extender: scoring, load factor, fallback, traces | gates 8, 9 and 11 pass; B5 places on a constructed skew |
| 4 | Crossover: measured runs of B0 to B5 on `netcup` and `gcp`, bandwidth sweep, report | §6.6 charts from byte counters |

B2 (#56) and the harness are the long poles. They start alongside Phase 3,
not after it.

## 9. Risks

| Risk | Handling |
|---|---|
| nix-snapshotter does not run on K3s | B5s is optional; the host store is the main design |
| Workload paths already in the NixOS system closure | §6.2 rule; bench workloads come from separate nixpkgs commits |
| Compressible fixtures inflate OCI's advantage, since LRScheduler counts compressed bytes | the incompressible `dense` pair, and both size measures reported |
| Kubelet image-list lag skews B2 in bursts | stated as a deviation; burst results for B2 carry the note |
| A single VPS cannot host a cluster | `netcup` needs several VPS nodes over WireGuard; the node count is still open ([evaluation.md](./evaluation.md#open-questions)) |
