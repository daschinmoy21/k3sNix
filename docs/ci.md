# CI and the test harness

CI checks **correctness and edge cases**. It does not measure speed: shared
GitHub runners are too noisy for timing, so benchmark runs happen on our own
machines (see [evaluation.md](./evaluation.md)). What CI does measure, and
compare against `main` on every PR, is deterministic or close to it: byte
counters, placement, image sizes, and the agent's and extender's memory,
CPU, goroutines and file descriptors.

Every tier runs through one script, so a CI failure reproduces locally with
the command the log prints.

| Tier | Command | What it covers | Needs | When CI runs it |
|---|---|---|---|---|
| Unit | `hack/test unit` | gofmt, vet, `go test -race`, including the fault tests below | Go | every PR and push (`ci.yml`) |
| Scripts | `hack/test scripts` | shell syntax, the metrics comparison's tests, actionlint | Python 3.11+ | every PR and push (`ci.yml`) |
| Flake | `nix flake check` | Go tests in the sandbox, package, closures, comparison | Nix | every PR and push (`ci.yml`) |
| k3d smoke | `hack/test k3d` | three K3s nodes in Docker: missing bytes, peer NARs, origin, delta fetch, placement, extender fallback, host-store pods, GC | Docker | when its paths change, nightly (`e2e.yml`) |
| Bench workloads | `hack/test bench` | real nginx, curl and redis from pinned nixpkgs plus an incompressible ladder on k3d: mass rebuild, point release, sharing, peers, readiness ([workloads.md](./workloads.md)) | Docker or rootless Podman | when its paths change, nightly (`e2e.yml`) |
| NixOS VMs | `hack/test vm [NAME]` | real K3s nodes with a real Nix store and GC, containerd and Docker | `/dev/kvm` | when their paths change, nightly (`e2e.yml`) |

`hack/test vm --list` prints the VM tests the flake defines (`.#tests`); the
job is a no-op until they exist. Each test runs through its driver
(`.#tests.<name>.driver`), outside the build sandbox, so a failing test still
leaves its logs and a cached result never skips a run.

## Triggers

`e2e.yml` decides per suite with `dorny/paths-filter`:

- **k3d** runs when `cmd/`, `internal/`, `go.mod`, the deploy manifests,
  closures, `testdata/`, the flake, or the harness scripts change.
- **bench** runs when the agent, extender, deploy manifests, bench
  workloads (`nix/workloads-bench.nix`, `nix/closures-bench.*`), `hack/bench`
  or the flake change.
- **VM** runs when the agent, extender, store, closure or NAR code, `nix/`,
  `deploy/nix-node/`, or the flake change.
- Docs-only changes run neither.
- **Nightly** (02:17 UTC) and `workflow_dispatch` run everything.
- The **`e2e-full`** label runs every suite on a PR.
- Adding any other label does not re-run anything.

The required check stays `ci.yml`. A path filter can miss a change that
breaks another component indirectly; the nightly run catches it within a day.

## Metrics and the PR comment

With `K3SNIX_E2E_ARTIFACTS=<dir>`, a passing k3d run writes
`<dir>/metrics-k3d.json` and a failing one writes `<dir>/diagnostics/`
(kubectl state, events, every pod's logs, each agent's `/metrics`). CI
uploads both as artifacts.

`metrics-<suite>.json`, schema 1:

```json
{
  "schema": 1, "suite": "k3d", "commit": "…", "ref": "…", "created": "…",
  "runner": {"os": "Linux", "machine": "x86_64", "cpus": 4, "ci": true},
  "notes": {"fallback_origin": "0"},
  "metrics": {"fetch_mid_churn_v2_fetched_bytes": {"value": 206248, "kind": "exact", "unit": "bytes"}}
}
```

A value of `null` means the run could not measure it (for example
`memory.peak` on a kernel without it). Kinds:

| Kind | Examples | Rule (`hack/metrics-thresholds.toml`) |
|---|---|---|
| `exact` | bytes fetched from peers and the origin, local hits, placement scores, GC removals, verify failures | any change fails |
| `size` | `k3snix:dev` image, agent and extender binaries, package closure | warn above +1%, fail above +5% |
| `resource` | resident and working-set memory, heap, cgroup peak, CPU seconds | warn above +10%, fail above +50%, ignore under 1 MiB |
| `count` | goroutines and open fds once idle | warn above +2, fail above +20 |
| `time` | suite wall time | warn above +25%, never fails |

On a PR, the `compare` job downloads the latest metrics from a `main` run
(push, nightly or dispatch), runs

```sh
hack/compare-runs.py --base <main dir> --head <pr dir> --out comment.md
```

and keeps one PR comment up to date with a table per kind: metric, main,
PR, Δ, Δ%, status. It fails when a metric passes its fail limit. When the
change is intended, add the **`expected-metrics-change`** label: the run
repeats, the table still shows the regressions, and the check passes.

The agent and the extender expose their own resource gauges on `/metrics`
for this (`internal/procstats`): `<prefix>_go_goroutines`,
`<prefix>_go_heap_inuse_bytes`, `<prefix>_process_open_fds` and
`<prefix>_process_resident_bytes`, with prefix `k3snix` for the agent and
`k3snix_extender` for the extender.

The same script compares benchmark runs from our own machines when they
write the same format.

## Edge cases covered

Unit tests (`internal/agent/fetch_faults_test.go`,
`internal/extender/extender_faults_test.go`, and the older tests they sit
beside):

- A peer that serves a truncated, oversized, empty or corrupt NAR, answers
  5xx, names another store path, gives an absolute, rooted or empty NAR URL,
  claims compression, or is unreachable: the fetch falls back to the origin,
  counts verify failures only for bad NAR bytes, and the store holds exactly
  the catalog NARs.
- A corrupt origin with no peer: 502, nothing published.
- An origin failing part way through a closure: the paths that verified
  stay, the failed one is not visible, and a retry fetches only the rest.
- Unknown closure by label, id or root: 404.
- `/v1/gc` on a Nix-daemon store: 400, pointing at `nix-collect-garbage`.
- Agents replying with malformed, non-JSON, negative, wrongly typed, empty
  or oversized bodies: score 0 and an agent error; `missing > total`, a zero
  total or an empty object: score 0 without an error.
- `Score` stays within 0 to 10 for any input, including overflow-sized
  values; odd `k3snix.io/root` annotations leave the pod to default scoring.

Already covered before: agent timeouts and 500s, corrupt peers,
coalesced concurrent fetches, no partial path on failure, shared paths
surviving GC, bad pod UIDs, a missing kubelet pods dir, dump-slot
exhaustion, IPv6 agent URLs, and, in the k3d smoke, extender-down fallback
and read-only store mounts.

Next, in the VM tier: GC during a fetch, store paths present on disk but not
valid in the Nix DB, peer partitions, `tc netem` bandwidth limits, node
join and leave, kubelet disk pressure, and IPv6.
