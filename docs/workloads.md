# Workloads

Two sets of workloads, for two jobs.

| Set | Defined in | Built by | Used by | Purpose |
|---|---|---|---|---|
| CI fixtures | `nix/workloads.nix` | `.#closures` (in `nix flake check`) | `hack/e2e-k3d.sh`, `.#comparison` | small, fast, deterministic; the k3d smoke's exact metrics depend on them, so they never change |
| Bench | `nix/workloads-bench.nix` | `.#closures-bench`, `.#closures-bench-large` | `hack/bench` | production-like: real nixpkgs software, real version churn, long-running services |

## CI fixtures

| Label | What | Notes |
|---|---|---|
| `churn-v1` … `churn-v4` | an 8 MiB zero-filled blob plus 200/272/352 KiB zero-filled payloads | the 1–5% version ladder; gzip shrinks it to almost nothing, so it is the compression best case |
| `share-a`, `share-b` | `pkgs.hello`, `pkgs.coreutils` | share glibc and its libraries |
| `unrelated-a`, `unrelated-b` | 64 and 96 KiB zero-filled blobs | negative control: nothing shared |

## Bench workloads

Three commits of the `nixos-26.05` channel, one week apart, all prebuilt on
cache.nixos.org (flake inputs `nixpkgs-bench-{old,prev,next}`):

| Input | Commit | Date | Change since the one before |
|---|---|---|---|
| `old` | `ac9f11f4` | 2026-11-14 | — |
| `prev` | `27fe68d2` | 2026-11-21 | glibc, openssl, gcc: every path of nginx was rebuilt |
| `next` | `e7f6af21` | 2026-11-28 | nginx 1.30.7 → 1.30.8 only |

Nothing is overridden: an override would miss the binary cache and build
from source.

| Label | Source | Paths | Size |
|---|---|---:|---:|
| `nginx-old` | `old.nginx` | 11 | 50.8 MiB |
| `nginx-prev` | `prev.nginx` | 11 | 50.8 MiB |
| `nginx-next` | `next.nginx` | 11 | 50.8 MiB |
| `curl-next` | `next.curl.bin` | 21 | 65.0 MiB |
| `redis-next` | `next.redis` | 74 | 188.1 MiB |
| `dense-v1` | 1 MiB of seeded SHA-256 bytes + version file | 3 | 1.0 MiB |
| `dense-v2` | `dense-v1` + a new 256 KiB seeded blob | 4 | 1.25 MiB |
| `py-numpy` (large set only) | `next.python3.withPackages [numpy]` | — | about 433 MiB |

### Scenarios

A scenario is a node holding `have` that must hold `want`. Its transfer is
the narSize of every path of `want` the node lacks, computed from the
manifests in `.#closures-bench` (`summary.json`). The build fails if a
scenario stops being what it claims.

| Scenario | have → want | Transfer | What it models |
|---|---|---:|---|
| `nginx-rebuild` | nginx-old → nginx-prev | 53,268,496 B, 11/11 paths (100%) | a glibc/openssl security bump: nothing is reusable, so cache-aware placement cannot help |
| `nginx-update` | nginx-prev → nginx-next | 2,168,528 B, 1/11 paths (4.07%) | a point release: the case k3snix is built for |
| `curl-after-nginx` | nginx-next → curl-next | 30,383,208 B, 17/21 paths (44.6%) | another app on the same libc: glibc, libidn2, libunistring and libgcc are shared, OpenSSL is not (curl links 3.6, nginx 4.0) |
| `redis-after-nginx-curl` | nginx-next + curl-next → redis-next | 125,841,888 B, 51/74 paths (63.8%) | a large service landing on a busy node |
| `dense-update` | dense-v1 → dense-v2 | 263,624 B, 3/4 paths (20.1%) | the churn ladder with incompressible bytes (gzip ratio 1.0002), for fair wire-byte comparisons |

## hack/bench

`nix develop -c hack/test bench` (or `hack/bench`) creates a three-node k3d
cluster with every node empty, deploys the agents, origin, extender and the
k3snix scheduler with the bench catalog, and runs:

| Step | Workload | Checked exactly |
|---|---|---|
| cold | nginx-old Deployment | fetch = whole closure, all from the origin |
| rebuild | roll out nginx-prev | fetch = `nginx-rebuild` transfer, all from the origin |
| update | roll out nginx-next | binds to the node holding nginx-prev (score 10); fetch = `nginx-update` transfer |
| curl | one-shot curl Pod | binds to the same node; fetch = `curl-after-nginx` transfer |
| redis | redis Deployment, TCP readiness | on that node, fetch = `redis-after-nginx-curl`; elsewhere (placement here is a score of about 4, so recorded, not asserted), fetch = the agent's prediction |
| peer | nginx-next kept off that node | fetch = whole closure, all from the peer, none from the origin |
| dense | `/v1/fetch` dense-v1 then dense-v2 | fetch = `dense-update` transfer |
| large | `/v1/fetch` py-numpy (with `K3SNIX_WORKLOAD_SET=large`) | fetch = whole closure |

Pods run their software from the node store mounted read-only at
`/nix/store`, as uid 1000, with `/tmp` on an emptyDir: nginx serves on 8080
with an HTTP readiness probe, redis listens on 6379 with a TCP probe.

It writes `metrics-bench.json` (schema 1, suite `bench`) with
`K3SNIX_E2E_ARTIFACTS=<dir>`:

- **exact:** fetched, origin, peer bytes and local hits per step, extender
  scores on the warm node, origin and peer totals, verify failures
- **time:** each step's init-container fetch time and time to Ready, suite
  wall time
- **resource and count:** agent memory, heap, goroutines, file descriptors

### Where it runs

| Where | How | What the numbers are for |
|---|---|---|
| CI (`e2e.yml`, job `bench`) | Docker on `ubuntu-latest`, when the bench paths change, nightly, or with `e2e-full` | exact byte counts against main; times only warn |
| netcup (x86_64, no KVM) | rootless Podman: `nix develop -c hack/test bench` picks up the Podman socket and runs the kubelet in a user namespace | timing on a fixed machine; compare two runs with `hack/compare-runs.py` |
| oracle (aarch64, no KVM) | the same, once the flake builds for `aarch64-linux` (follow-up) | timing on ARM |

Only compare bench metrics from the same machine: NAR sizes differ between
architectures, and times differ between machines.

### Large set

`K3SNIX_WORKLOAD_SET=large hack/bench` adds a cold fetch of a Python data
stack (about 433 MiB) for bandwidth and disk runs on our own machines. CI does
not run it.
