# Evaluation Plan — Arms, Clusters, and Metrics

This document fixes what the final benchmark compares, where it runs, and what
it measures. It refines boxes 5 and 6 of Phase 2 in [phases.md](./phases.md).

The question the benchmark answers: **does placing pods by missing Nix store
bytes, and delivering those bytes from peers and a LAN origin, start pods
faster and move fewer bytes than vanilla K3s and than a layer-aware scheduler
(LRScheduler)?** It also answers a second question: **does k3snix need
nix-snapshotter, or does a plain host store do as well?** The preferred
outcome is the second: same or better numbers without nix-snapshotter.

## Delivery designs

Two ways to get a pod's software onto a node are compared.

**OCI images (baselines).** The workload is an OCI image pulled from a registry
inside the cluster. The runtime unpacks its layers into its own image store.

**Host store (k3snix, preferred).** The workload is a Nix closure. No
snapshotter and no containerd changes are involved:

1. The pod names its root store path (for example `/nix/store/…-app`). The
   extender resolves it through the catalog, whose manifests record `root`.
   The closure ID is still the fingerprint, never an annotation value.
2. The extender scores nodes by missing NAR bytes.
3. An init container asks the node agent to fetch the missing paths, peers
   first and origin second. The agent verifies each NAR against its narinfo
   before the path becomes visible, and adds a GC root for the pod.
4. The app container runs from a small shared image with the host
   `/nix/store` mounted **read-only**, and executes the store path directly.
5. On pod deletion the agent removes the pod's GC root.

Consequences to state in the report:

- Every pod can read the whole host store (read-only). Isolation is weaker
  than nix-snapshotter's per-pod rootfs. A CSI driver that mounts only the
  pod's closure is a stretch goal.
- The workload namespace needs a Pod Security level that allows `hostPath`.
- The agent needs the host nix-daemon socket to add paths and GC roots.
- Nodes need multi-user Nix, not NixOS.

**nix-snapshotter (optional run).** The pod rootfs is assembled from store
paths by the nix-snapshotter containerd plugin. It needs NixOS (the pinned
version has only a NixOS module and a rootless Home Manager module; its manual
install guide is empty) and works with containerd only.

## Arms

| B | Arm | Scheduler | Delivery | Runtimes |
|---|---|---|---|---|
| B0 | `vanilla` (coarse images) | default kube-scheduler (includes ImageLocality) | single-layer OCI images | containerd, docker |
| B1 | `vanilla` (fine images) | default kube-scheduler | layered OCI images | containerd, docker |
| B2 | `lrscheduler` | LRScheduler, reimplemented | layered OCI images | containerd, docker |
| B3 | `lrscheduler-p2p` | LRScheduler, reimplemented | layered OCI images, layers shared between nodes (K3s embedded registry mirror) | containerd |
| B4 | `default-hoststore` | default kube-scheduler | host store | containerd, docker |
| B5 | `k3snix` | k3snix extender | host store | containerd, docker |
| B5s | `k3snix-snapshotter` | k3snix extender | nix-snapshotter | containerd |

The B numbers are the baselines of [spec.md](./spec.md#5-baselines). B0 and
B1 are one arm, `vanilla`, run at the two image granularities. The harness
names a run by arm and granularity, and the report names it by B number. B3
needs a peer layer cache for OCI. K3s ships one, the embedded registry mirror
(Spegel). It works through containerd only, so B3 has no docker run. The
`lrscheduler-p2p` arm starts the K3s server with `--embedded-registry`, and
every node mirrors the in-cluster registry through it (#88). Nodes find each
other on port 5001 and fetch layers from each other's K3s supervisor on
6443, so both are open between all nodes on that arm. The mirror is
on for the whole cluster, so B3 runs on a cluster of its own, and the
harness runs only B3 where every node's `k3snix.io/arm` label says
`lrscheduler-p2p`.

`default-hoststore` separates the two effects: `k3snix` against it is the gain
from placement, and it against `vanilla` is the gain from delivery. Without it
a win cannot be attributed to either.

The docker runtime is K3s started with `--docker` (bundled cri-dockerd). It
matches the LRScheduler paper, which used Docker 20.10. Runtimes are never
mixed within a comparison: every arm is compared against the others on the
same runtime.

**Decision rule for nix-snapshotter.** If `k3snix` on the host store matches
`k3snix-snapshotter` within run-to-run dispersion on time-to-ready and bytes
moved, the host store is the recommended design and the snapshotter run is
reported as a comparison. The #1 spike is time-boxed; if nix-snapshotter does
not run on K3s within it, the `k3snix-snapshotter` arm is dropped and the
report says why.

**Scoring rule of the `k3snix` arm.** The extender scores a node
10 × (1 − missing ÷ max(closure size, `-scale-bytes`)). With `-scale-bytes=0`
that is held-share scoring, the rule of the offline model
(`internal/compare`), the live Docker comparison (`hack/k3s-docker-live.sh`),
the k3d smoke and the NixOS cluster test, and `deploy/30-extender.yaml`
runs it, so the measured `k3snix` arm uses it too. The flag's default,
256 MiB ([spec.md](./spec.md) section 4.3), is above every bench closure
(redis-next, the largest, is 188 MiB; nginx 50 MiB, curl 64 MiB, dense
1 MiB): under it a node missing all of nginx still scores 8 against 10, and
the load factor can outweigh the cache signal. Held share is also the rule
LRScheduler's layer term follows, so the two arms are compared on the same
cache signal (#101). One comparison run measures the default (see the run
plan). Every run records the value its extender ran with as
`run.scale_bytes`, read from the deployed extender (`hack/harness.py`; null
for the arms the extender does not schedule), and the results table names
any value other than 0 next to the arm.

The `k3snix` extender weighs its cache score by node load in the same way as
LRScheduler's dynamic weight (`h_CPU = 0.6`, `h_STD = 0.16`; see
[phases.md](./phases.md), box 3), so the utilisation-spread metric compares
placement rules, not a load-blind rule against a load-aware one.

## LRScheduler baseline

The authors published their code
([pwtttttt/Layer-Scheduler](https://github.com/pwtttttt/Layer-Scheduler)), but
it can't be used as it stands. It has no license, so it can't be copied or
forked into this repo. It targets the Kubernetes 1.23 scheduling framework,
whose plugin interface and config version K3s 1.36 no longer has. It reads
each node's images through the Docker daemon on port 2375, so it can't run on
containerd. Its registry host and a cache file path are also hard-coded. So
LRScheduler is reimplemented from the paper (arXiv 2506.03694, MSN 2024),
following the authors' code wherever the paper leaves a detail open, as a
scheduling-framework Score plugin in a
separate Go module (`baselines/lrscheduler/`). The main module keeps zero
Kubernetes dependencies. An extender cannot reproduce the score faithfully
because extender scores are capped at 10 and rescaled.

- Layer score: `S_layer = (bytes of the pod image's layers present on the node
  / total image bytes) × 100`
- Final score: `S = ω · S_layer + S_k8s`
- Dynamic weight, per node: `ω = ω1 = 2` when the node holds more than
  `h_size` of the image (`D > h_size`), its requested CPU share is below
  `h_CPU`, and its CPU and memory shares are balanced
  (`|cpu − mem| / 2 < h_STD`). Otherwise `ω = ω2 = 0.5`. The paper's
  thresholds are `h_size = 10`, `h_CPU = 0.6` and `h_STD = 0.16`.
- Layer metadata polled from the registry's `/v2/_catalog` every 10 s, as in
  the paper

`.#lrscheduler` is the upstream kube-scheduler 1.36.4 with the plugin added.
It runs with `config.yaml`, which adds the plugin at weight 2 to the default
plugins (the paper's `S_k8s`, `ImageLocality` included). It reads the
registry address from `LRSCHEDULER_REGISTRY`, as host:port. Given `--config`,
kube-scheduler ignores `--kubeconfig`, so it runs as a pod, like
`deploy/31-scheduler.yaml`, or the config names a kubeconfig. The plugin returns
`ω · S_layer / 2`, because a score may be at most 100, so that weight ×
score is `ω · S_layer`.

Where the paper is silent, the plugin does what the authors' code does:

- `h_size` is 10 MiB, compared against the held bytes in whole MiB rounded
  down, so a node needs at least 11 MiB of the image.
- Layer sizes are the compressed sizes in the registry's manifests.
- `S_CPU` and `S_STD` count the request of the pod being scheduled as well as
  the node's pods.
- Only the pod's containers' images count, not its init containers'.
- The score is rounded down twice: `⌊ω · ⌊S_layer / 2⌋⌋`.

Deviations from the paper and the authors' code are recorded next to the
code. They are K3s instead of Kubernetes 1.23, containerd as well as Docker,
and the following:

- A node's layers come from the images the kubelet reports in the node's
  status, not from each node's Docker API on port 2375. The kubelet reports
  at most 50 images per node, and it lists the runtime's images only every
  30 s before writing a changed list into the node status (within 10 s). So
  a just-pulled image counts up to about 40 s late: in a pod burst, pods
  scored in that window see no layers on the node that pulled first, and
  spread as with the default scheduler.
- The node's requested share is what the scheduler holds for it, including
  assumed and pending pods. The authors' code asks the API server for the
  node's Running pods on every Score call.
- A layer shared by two of the pod's containers counts once; the authors'
  code counts it once per container.
- The layer cache stays in memory instead of the authors' `cache.json`.

Consequence for the pinned workloads: `D` counts compressed bytes, and the
churn images are about 8 MB of zero-filled payload, which compresses to about
10 KB. So no node ever holds more than `h_size` of a churn image, and every
churn pod gets `ω2 = 0.5`: the layer score adds at most 50 to `S_k8s`.
share-a and share-b (about 13 and 18 MB compressed) reach `ω1` only on a node
that already holds most of their layers. This follows the paper's rule, and
the report states it. An incompressible churn payload would change it for
every arm (#64).

## Workloads and images

All arms run the same software: the pinned closures from `nix/closures.nix`
(churn ladder v1 to v4, the glibc-sharing pair, the unrelated pair) plus a pod
burst. OCI images for the baselines are built from those same closures in two
granularities:

- **fine**: `dockerTools.buildLayeredImage`, about one layer per store path
  (up to its layer limit). This is the strongest case for LRScheduler.
- **coarse**: a single-layer image, like a typical Dockerfile build.

Both are `nix/images.nix`, `.#ociImages.<granularity>.<label>`. Besides the
store paths, each image has one customisation layer, which is identical in
every image and holds `/k3snix-sleep`, the static binary OCI pods run, since
most closures have no program of their own. The server serves them from an in-cluster registry
(`k3snix.node.serveRegistry`): `docker-registry` on its private address,
which `k3snix-registry-push` fills with `k3snix-oci/<label>:<granularity>`
for every closure at boot.

The measured runs use the bench workloads (`nix/workloads-bench.nix`), so the
OCI arms need their images too (#64): `.#ociImagesBench.<granularity>.<label>`,
from the same `nix/images.nix`. A node's `k3snix.node.workloads` (`ci` by
default, or `bench`) picks which set its registry serves, and must match the
cluster file's `workloads`. `nix build .#bench-images-check` proves gate 10
for them: every fine and coarse image holds exactly its closure's paths plus
the shared layer (fine: one layer per path, 3 to 74 paths). It downloads the
bench closures, so it is not in `nix flake check`.

Granularity is a crossover axis: k3snix's placement advantage over LRScheduler
is expected to be small on fine images and larger on coarse ones.

## Clusters

| Cluster | Machines | Network | Used for |
|---|---|---|---|
| `local` | NixOS VMs on the dev machine (k3d for the Phase 1 smoke) | virtual, same host | correctness only; no reported timings |
| `netcup` | netcup VPS nodes | WireGuard between nodes | commodity VPS numbers, limited bandwidth |
| `gcp` | n2 VMs in one zone, internal IPs | VPC | clean numbers and the bandwidth sweep |

Rules:

- One NixOS node configuration in the flake, with one variant per arm and
  runtime, is shared by every cluster. Only hardware and network settings
  differ. NixOS is required only for `k3snix-snapshotter`, but using it on
  every node keeps the OS constant.

  The configuration is `nixosModules.node` (`nix/node.nix`). A cluster
  imports it with its own hardware module and sets `k3snix.node`: `arm`,
  `runtime`, `role`, `serverAddr`, `tokenFile`, `privateInterface`,
  `nodeIP` (its address on `privateInterface`) and, for the OCI arms,
  `registry`, plus `serveRegistry` on the server. Every variant:

  - runs the same K3s, with traefik and servicelb disabled on every arm,
    and labels the node `k3snix.io/arm` and `k3snix.io/runtime`;
  - on `docker`, starts K3s with `--docker`, and both runtimes pull from
    the in-cluster registry over plain HTTP;
  - disables the kubelet's image GC, its disk eviction and automatic nix
    GC, since stores are reset between runs and never collected during one.
    Nothing frees disk space during a run, so nodes need the headroom
    (`nix build .#tests.node-eviction -L` fills a node's disk to 98%);
  - on the host-store arms, prepares `/nix/var/nix/gcroots/k3snix` for the
    agent's per-pod roots;
  - opens only SSH publicly. The K3s, kubelet, flannel, agent and registry
    ports are opened on `privateInterface` alone.

  The `nodeVariants` flake check evaluates every arm, runtime and role and
  checks those differences. `k3snix-snapshotter` is not yet a variant: it is
  added, importing `nixosModules.k3s-with-snapshotter`, only if the #1 spike
  succeeds.
- `hack/provision.py` builds the `netcup` and `gcp` clusters (#62). Each
  node runs `nixosModules.cluster-node` (`nix/cluster-node.nix`): the node
  module plus a disko disk layout, a boot loader that works on BIOS and UEFI,
  DHCP on `eth0`, root SSH by key, and on netcup WireGuard (`wg0`,
  `10.70.0.0/24`) as the private network; on GCP it is the VPC's internal
  network on `eth0`. `lib.clusterNodes` turns a cluster file into one
  configuration per node, and the `clusterNodes` flake check evaluates
  sample netcup and GCP clusters.

  `gcp-create` makes n2 VMs in one zone with standard provisioning (no
  spot) and `gcp-delete` removes them; `netcup-init` takes existing VPS,
  one per node. `install` puts NixOS on every node with nixos-anywhere,
  copying the join token, WireGuard key and a pre-made SSH host key to the
  node's disk (never the store), and pins that host key for every later
  SSH. `switch` rebuilds the nodes for another arm or runtime and relabels
  them, since K3s sets `--node-label` only when a node joins. `measure`
  runs ping and iperf3 between every pair of nodes on the private network
  and records the median RTT and the lowest bandwidth in the cluster file,
  which is also the harness's. The API server listens only privately;
  `tunnel` forwards it to `localhost:6443` for `kubectl` and the harness.
  `deploy` applies the manifests of `deploy/` that the cluster's arm needs,
  so run it after `install` and after every `switch`; the nodes carry the
  images. The origin runs on the server, next to the registry, so host-store
  and OCI bytes leave the same machine. Origin and agents serve gzip, the
  codec of the registry's layers (#44). The origin compresses every package
  when it starts and keeps it, as the registry holds its layers compressed.
  An agent keeps the compressed copy of each package it fetched and serves
  that to peers, as containerd does with the layers it pulled. Only a package
  it did not fetch, one from the node's own system, is compressed when a peer
  first asks for it. The agent runs on the workers only:
  on the server it would find the origin's closures in its own store and
  serve them as peer bytes.
  Rerunning `install` after an interrupted run skips the nodes that
  finished and installs a node left in the kexec installer as root.

  First GCP cluster (2026-12-23): one server and three workers,
  `n2-standard-4` (4 vCPU, 15992 MiB) in `us-central1-a`. RTT over the
  internal network was 0.25 to 0.32 ms per pair (median 0.302 ms), and
  iperf3 gave 9.41 to 9.60 Gbit/s per pair (lowest 9411.6 Mbps). The VPC is
  not the bottleneck at these speeds, so the sweep's `tc` limit decides the
  bandwidth a run sees.
- At least one server and three workers per cluster (the paper used one and
  four).
- The agent (9860), origin, and registry listen only on the private network.
  Nothing is exposed on a public IP.
- GCP clusters are created by script and deleted after each session. No spot
  VMs for measured runs.
- Between runs, node stores, runtime image stores, and the registry are reset
  to the scenario's starting state with `k3snix-store-state`
  (`nix/store-state.nix`), which every node has on its path. The harness runs
  it as root on each node:

  1. Delete the workload pods, then `k3snix-store-state reset` on every node.
     It removes the agent's GC roots, runs `nix-collect-garbage`, removes
     every baseline image from the runtime, and, on the registry node,
     pushes back any image the registry lost. Then restart the agent
     DaemonSet, so no agent scores or serves a path it no longer holds.
  2. Seed the state. warm, sharing and unrelated put the scenario's seed
     label on one node: `seed-closure ROOT` fetches it through that node's
     agent on the host-store arms, and `seed-image LABEL GRANULARITY` pulls
     its image on the OCI arms. skew is a real deploy instead: the v1 label
     runs as a pod through the arm under test, and once it is Ready the pod
     is deleted. Nothing is collected during a run, so its node keeps the
     paths or image.
     Seeding moves bytes that the agents and the registry count, so the
     harness reads every counter after seeding and reports only what changed
     during the trace.
  3. `k3snix-store-state snapshot` on every node prints JSON: the node, arm,
     runtime, a UTC timestamp, the store paths outside the node's system
     closure and the baseline images it holds. The harness saves one per
     node beside the run's result file.

  `nix build .#tests.cluster-containerd -L` (and `-docker`) checks each step.

The flake is `x86_64-linux` only, so every node is x86-64.

## Metrics

Per run, per pod:

- time to ready (p50, p95, p99)
- bytes from origin or registry, bytes from peers, local hits
- download time
- scheduling latency per decision
- disk bytes in `/nix/store` against the runtime's image store

Per run, per cluster:

- resource balance, and CPU on the warmest node
- predicted against actually fetched missing bytes (host-store arms)
- cache-hit ratio

How `hack/harness.py` gets them (#64):

- **An OCI pod's bytes** come from the registry's access log on the server,
  read from a journal cursor taken just before the first pod: the layer and
  config blobs each node was sent, matched to the pod by node and image.
  Manifests are left out, as narinfos are for the host store. Pods of one
  image on one node share one pull, which counts for the first of them.
- **B3's peer bytes** are the blobs a node's containerd gained during the
  run less what the registry sent it. Only the registry logs its transfers,
  so this is a difference, not a counter.
- The run fails instead of recording too few bytes: if a node that lacked an
  image shows no transfer of it, or if the registry sent layers to a node
  that ran no pod of that image.
- **`local_hits`** counts store paths on the host-store arms and image layers
  on the OCI arms, so compare arms by `cache_hit_ratio`: the share of the
  bytes the run's pods needed that was already on their node. It is in NAR
  bytes on the host-store arms and compressed bytes on the OCI arms.
- **`predicted_bytes`** is each agent's missing-bytes answer when the pod's
  fetch starts, and `fetched_bytes` the NAR bytes it then downloaded. They
  differ only when two pods fetch one path at once.
- **`warmest_cpu`** is the highest, and `balance_std` the population standard
  deviation, of the workers' CPU use from `/proc/stat` between just before
  the first pod and the end of the run. This is not LRScheduler's `h_STD`,
  which is one node's CPU and memory imbalance.
- **`store_bytes`** and **`image_store_bytes`** are the disk bytes the
  workers gained from the reset to the end of the run, so the seeded state
  counts: workload paths in `/nix/store`, and the runtime's whole directory.
  The latter holds the pulled layers of the OCI arms and, in the agent's
  container, the compressed packages it keeps for peers.

Every result records the cluster, node specs, measured RTT and bandwidth
between nodes, runtime, arm, image granularity, scenario, and the git commit.

Each run writes one result file in the schema `hack/results.py` documents and
checks (`k3snix-result/1`). The file holds the run's metadata, including its
B number, workload set, store state, the `tc` limit between nodes (null when
unshaped; see below) and trace settings (the gap for a trace of several pods, the
replicas for a burst; null otherwise), one record per pod and the cluster
metrics; a value the run could not measure is null. A pod's `bytes_origin`
and `bytes_peer` are bytes on the network, gzip layers or NARs as sent, so
they compare across arms; `nar_bytes_origin` and `nar_bytes_peer` are the
uncompressed NAR bytes, null for the OCI arms.

`hack/results.py DIR` turns a directory of result files into two tables, pods
and cluster metrics, with one row per cluster, runtime, workload set,
scenario, store state, shaping, trace settings, arm and granularity, and each
cell the median across repetitions with the min to max range. A row with
fewer than the 5 repetitions spec.md asks for shows its runs as "n of 5".
Two files for the same repetition of a row are refused, so a redo must
replace the run it repeats. A pod that never became ready (`ready_s` null,
and `node` null if it was never scheduled) is counted under Failed pods, and
its run is left out of the ready-time cells. Time to ready uses nearest-rank
percentiles, so with few pods p99 is the slowest pod.

The pods come from `hack/trace.py SCENARIO --seed N`, by default from the
bench workloads. The ci fixtures (`--workloads ci`) are for smoke tests only:
their sharing pair (`hello`, `coreutils`) is in NixOS system closures, so every
node scores alike, and their churn ladder is zero-filled, the compression best
case. The store state (#60) first deploys the scenario's seed label on one
node, and the trace schedules what follows:

| Scenario | Store state | Seed label | Trace |
|---|---|---|---|
| churn | skew | `nginx-old` | `nginx-prev` (full rebuild), `nginx-next` (one-package bump) |
| sharing | sharing | `nginx-next` | `curl-next`, `redis-next` |
| unrelated | unrelated | `dense-v1` | `nginx-old` |
| dense | skew | `dense-v1` | `dense-v2`, the incompressible churn control |
| burst | cold or warm | – (warm: `nginx-next`) | `nginx-next` replicas at once |

The seed draws only the gaps between pods, so every arm replays the same
labels in the same order.

`hack/harness.py` runs it all. `run` does one run: one arm and granularity on
one scenario. It resets every node (`k3snix-store-state reset`, then an agent
restart on host-store nodes), sets up the store state (skew by deploying the seed label through
the arm under test, the others by seeding one worker the seed picks, the same
for every arm), saves a snapshot of every node, and, for the OCI arms, waits
until every node's `status.images` lists exactly the images its snapshot holds
(the kubelet refreshes that list only every ~30 s, and ImageLocality and
LRScheduler read nothing else; the run fails if it has not caught up in
120 s). Then it replays the trace and writes
the result file once every pod is Ready or the timeout passes. `campaign`
runs every arm the cluster supports (or the `--arm` ones) for each scenario
and repetition, with the arm order shuffled per repetition. Repetition R uses
seed `N*1000+R`, so repetitions differ in their gaps and seeded worker while
every arm within one sees the same; `--store-state` applies to burst runs
only. Which arms a cluster supports comes from its nodes' `k3snix.io/arm`
labels, which must all be of one kind: host-store nodes run every arm but B3,
`vanilla` or `lrscheduler` nodes run B0 to B2, and `lrscheduler-p2p` nodes
run B3. Clusters are described by a small JSON file (nodes, SSH addresses,
registry, catalog, workload set, measured RTT and bandwidth; see the
script's help). The cluster must already run
the k3snix components and LRScheduler (`deploy/32-lrscheduler.yaml`, image
`.#imageLrscheduler`).

Host-store pods run `sleep` from the preloaded `k3snix:nix` image with the
closure fetched by the agent; OCI pods run `/k3snix-sleep` from their own
image. Each pod is timed from just before its request; pods due together, as
in a burst, go in one request so they reach the scheduler at once. Changes are
stamped as a `kubectl get -w` stream delivers them (the VM tests, which reach
the API through the test driver, poll instead). `nix build .#tests.cluster-containerd -L` (and
`-docker`) runs churn once on every arm with the CI fixtures, and
`nix build .#tests.p2p -L` runs it on B3, after checking that a worker pulls
an image from its peer while the registry is stopped.

## Correctness gates

[spec.md §7](./spec.md#7-correctness-gates): no timing from an arm is
reported until every gate passes on that arm and runtime on the `local`
cluster. What proves each gate (#63), with unit tests from `nix flake check`
and VM tests from `nix build .#tests.<name> -L`:

| Gate | Arms | Unit tests | VM tests |
|---|---|---|---|
| 1 Integrity | B4, B5 | `TestFetchSkipsCorruptPeer`, `TestFetchFailsOnCorruptOriginAndLeavesNoPartialPath`, `TestNARRefusedWhenDumpDisagreesWithCatalog`, `TestOriginNARProbeRejectsBadNAR` | `agent-nix`, `cluster-*`: `nix-store --verify-path` on fetched paths |
| 2 No partial visibility | B4, B5 | `TestFetchFailsWithoutSourceAndLeavesNoPartialPath`, `TestFetchRetryAfterMidClosureFailureFetchesOnlyTheRest`, `TestDumpEvictionRemovesTempFile`, `TestRestoreRefusesExistingDestination`, `TestSkipsPathsNixIsWriting` | |
| 3 Coalescing | B4, B5 | `TestFetchCoalescesConcurrentRequests`, `TestCoalescedDump`, `TestCoalescedWaitersShareOneSlot`, `TestLeaderCancelDoesNotFailWaiters` | |
| 4 Peers before origin | B4, B5 | `TestFetchOriginThenPeer`, `TestFetchFallsBackFromUnreachablePeer` | `cluster-*`: a cold worker's fetch is all peer bytes, by its counters and the peer's |
| 5 Delta only | B4, B5 | `TestFetchOnlyTheDelta` | `cluster-*`: fetched = predicted = the extender's missing bytes, and the cold worker ends holding the whole closure |
| 6 Read-only store | B4, B5 | | `hoststore-*`, `cluster-*`: a pod's write to `/nix/store` fails |
| 7 GC safety | B4, B5 | `TestPodRootsKeepSharedPaths`, `TestRunningCollectionKeepsPathsCountedValid`, `TestReconcileDropsHoldsOnlyWhenNoFetchRuns` | `cluster-*`: roots keep hello through `nix-collect-garbage` until its pods go |
| 8 Fallback | B5, B2 | `TestPrioritizeAgentTimeoutScoresZero`, `TestFailedAgentScoresAsColdNode`, `TestPrioritizeBadAgentRepliesScoreZero`; B2: `TestRefreshKeepsGoingPastATagThatFails`, `TestLayerScoreOfAnUnknownImageIsZero` | `cluster-*`: with the extender scaled to 0, a k3snix pod still schedules |
| 9 Resource fit | B5, B2 | `TestFilterPassesNodesThrough`, `TestLoadedWarmNodeLosesOnSmallClosure`, `TestBurstSpreadsOffTheWarmNode`; B2: `TestScoreWeighsTheLayerShareByTheNodesLoad` | `cluster-*`: a taint keeps a pod off the only warm node, and a burst of six does not pile onto it |
| 10 Same software | B0 to B3 | `TestCheckRejectsImageThatDiffersFromManifest`, `TestCheckRejectsDifferentPathlessLayers` | `checks.comparison`: every image holds exactly its closure's paths plus the shared layer |
| 11 Placement explained | B5 | `TestSkippedCycleTraceHasNoLoadFactor` | `cluster-*`: the placed node has the top logged score |

Gates 1 to 7 are about the agent's delivery, which only the host-store arms
use; the OCI arms get the runtime's own pull, checked by layer digest. Gates
8, 9 and 11 are about a scorer: B5's extender, and for 8 and 9 B2's plugin.
Every arm also runs churn once through `hack/harness.py`, and every pod must
become Ready: `cluster-*` for B0, B1, B2, B4 and B5, `p2p` for B3.

Passes, one row each. A failing gate is a bug to fix before the measured
runs, not a data point.

| Date | Commit | Test | Result |
|---|---|---|---|
| 2026-12-21 | b080bc5 | `goTests`, `comparison` | pass |
| 2026-12-21 | b080bc5 | `p2p` (B3) | pass |
| 2026-12-21 | b080bc5 | `hoststore-containerd`, `hoststore-docker`, `agent-nix` | pass |
| 2026-12-21 | 6d825ac | `cluster-containerd` (B0, B1, B2, B4, B5) | pass |
| 2026-12-21 | 6d825ac | `cluster-docker` (B0, B1, B2, B4, B5) | pass; burst: warm node damped after the first replica, 1 of 6 on it |
| 2026-12-21 | 6d825ac | k3d smoke (`hack/test k3d`) | pass |

## Run plan

- `local`: every arm and runtime once, as a correctness pass. For the
  host-store arms this is `nix build .#tests.cluster-containerd` and
  `.#tests.cluster-docker`: one server and three workers from
  `nixosModules.node`, the agent, extender and second scheduler from
  `deploy/`, and extender placement (held-share scoring, `-scale-bytes=0`),
  peer-first fetch and GC roots checked by counters and the extender trace. The same test checks the registry: it
  holds every closure at both granularities, and a worker pulls and runs
  both over plain HTTP. `vanilla` and `lrscheduler` join once LRScheduler
  exists (#56).

  On NixOS nodes the pinned hello and coreutils closures are almost all in
  every node's system closure already (a cold node misses 280 KB of hello's
  38 MB), so every node scores 10 and placement cannot separate them. The
  measured scenarios need closures whose bulk is not part of the node's own
  system.
- `netcup`: every arm on both runtimes, all scenarios, repeated runs in
  randomised arm order. Plus one comparison run: the sharing scenario on
  containerd, `k3snix` only, with the extender set back to the flag's
  default (`kubectl -n k3snix patch deploy k3snix-extender` to drop
  `-scale-bytes=0`, then restore it), as many repetitions as the main runs.
  It shows how much of `k3snix`'s result depends on the byte scale (#101).
- `gcp`: as `netcup`, plus a bandwidth sweep (0 to 30 Mbps with `tc`, matching
  the paper's range) on the churn and sharing scenarios.

  The sweep sets `shaped_mbps` in the cluster file, one value per campaign
  (#65). Before every run, after the store state is seeded, `hack/harness.py`
  runs `k3snix-shape` (`nix/shape.nix`) on every node: a `tc` token bucket
  on the private interface's egress at that rate, so every link between two
  nodes (peers, origin, registry, pod traffic) is held to it both ways. It
  reads the limit back from every node and stops if one differs, and with
  `shaped_mbps` null it removes any limit left over, so a result never
  records a limit that was not in force. A limit must be above 0, since
  0 Mbit/s carries nothing: the sweep's low end is its smallest positive
  rate. A campaign removes the limit when it ends; a single `run` leaves it.
  The limit is on the whole private interface, so the k3s control plane,
  the kubelet and the harness's polling share the shaped link. At the low
  end of the sweep this can stretch timings beyond the workload's own
  transfers, and low-bandwidth results should be read with that in mind.

The report presents crossover charts explained by byte counters, not a single
speedup figure.

## Open questions

- netcup node count: resolved in #62. One VPS per node, so four VPS for
  one server and three workers, joined by WireGuard.
