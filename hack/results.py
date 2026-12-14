#!/usr/bin/env python3
"""Check benchmark result files and render the results table as markdown.

    hack/results.py [--out FILE] PATH...

PATH is a result file or a directory of them (*.json). Each file is one run:
one arm, one scenario, one cluster, one repetition, in the schema below
(spec.md sections 6.5 and 6.6). Runs are grouped by cluster, runtime,
scenario, store state, shaped bandwidth, trace settings, arm and
granularity; each cell shows the median across repetitions with the min to
max range. A second table gives the cluster metrics per row the same way. A pod that never became ready
has ready_s null: it is counted under Failed pods, and its run is left out
of the ready-time cells. Exit status 2 on an invalid file, or on two files
for the same repetition of the same row.
Standard library only; run it with python3 -I.

Schema "k3snix-result/1". A null number means the run could not measure it.

    {"schema": "k3snix-result/1",
     "run": {"cluster", "nodes": [{"name", "cpus", "memory_mib"}],
             "rtt_ms", "bandwidth_mbps", "runtime", "arm", "b",
             "granularity" (coarse|fine for OCI arms, null otherwise),
             "scenario" (churn|sharing|unrelated|burst), "store_state"
             (skew for churn, warm for sharing and unrelated, cold or warm
             for burst), "shaped_mbps" (the tc limit between nodes, null when
             unshaped), "gap_s" (churn only, else null), "replicas" (burst
             only, else null), "repetition",
             "seed", "commit"},
     "pods": [{"name", "label", "node" (null: never scheduled),
               "ready_s" (null: never ready),
               "scheduling_s",
               "download_s", "bytes_origin", "bytes_peer", "local_hits"}],
     "cluster": {"balance_std", "warmest_cpu", "predicted_bytes",
                 "fetched_bytes", "cache_hit_ratio", "store_bytes",
                 "image_store_bytes"}}
"""

import argparse
import glob
import json
import math
import os
import statistics
import sys

SCHEMA = "k3snix-result/1"
# Arm -> B number per granularity (spec.md section 5). None: no granularity.
ARMS = {
    "vanilla": {"coarse": "B0", "fine": "B1"},
    "lrscheduler": {"coarse": "B2", "fine": "B2"},
    "lrscheduler-p2p": {"coarse": "B3", "fine": "B3"},
    "default-hoststore": {None: "B4"},
    "k3snix": {None: "B5"},
    "k3snix-snapshotter": {None: "B5s"},
}
CONTAINERD_ONLY = {"lrscheduler-p2p", "k3snix-snapshotter"}
# The store states each scenario runs from (spec.md section 6.3): the trace
# assumes the state already deployed hack/trace.py's SEED label, so churn
# needs the v1 deploy (skew) and sharing and unrelated a seeded node (warm).
STATES = {"churn": {"skew"}, "sharing": {"warm"}, "unrelated": {"warm"}, "burst": {"cold", "warm"}}
# Only churn's trace has more than one pod, so only it has gaps.
GAPPED = {"churn"}
B_ORDER = ["B0", "B1", "B2", "B3", "B4", "B5", "B5s"]
RUN_KEYS = {
    "cluster": str, "nodes": list, "rtt_ms": "num", "bandwidth_mbps": "num",
    "runtime": str, "arm": str, "b": str, "scenario": str,
    "store_state": str, "shaped_mbps": "num?", "gap_s": "num?", "replicas": "int?", "repetition": int, "seed": int,
    "commit": str,
}
POD_KEYS = {
    "name": str, "label": str, "node": "str?", "ready_s": "num?",
    "scheduling_s": "num?", "download_s": "num?", "bytes_origin": "num?",
    "bytes_peer": "num?", "local_hits": "num?",
}
# Cluster metrics and their column titles, in table order.
CLUSTER_COLS = {
    "predicted_bytes": "Predicted MiB", "fetched_bytes": "Fetched MiB",
    "cache_hit_ratio": "Cache hit", "warmest_cpu": "Warmest CPU",
    "balance_std": "Balance std", "store_bytes": "Store MiB",
    "image_store_bytes": "Image store MiB",
}
CLUSTER_KEYS = list(CLUSTER_COLS)


class Invalid(Exception):
    pass


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check(obj, keys, where):
    if not isinstance(obj, dict):
        raise Invalid(f"{where}: not an object")
    for k, t in keys.items():
        if k not in obj:
            raise Invalid(f"{where}: missing {k}")
        v = obj[k]
        ok = (
            _is_num(v) if t == "num"
            else v is None or _is_num(v) if t == "num?"
            else v is None or isinstance(v, int) and not isinstance(v, bool) if t == "int?"
            else v is None or isinstance(v, str) if t == "str?"
            else isinstance(v, t) and not isinstance(v, bool)
        )
        if not ok:
            raise Invalid(f"{where}.{k}: bad value {v!r}")


def validate(doc):
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise Invalid(f"schema is not {SCHEMA}")
    run = doc.get("run")
    _check(run, RUN_KEYS, "run")
    if "granularity" not in run:
        raise Invalid("run: missing granularity")
    arm, gran = run["arm"], run["granularity"]
    if gran is not None and not isinstance(gran, str):
        raise Invalid(f"run.granularity: bad value {gran!r}")
    if arm not in ARMS:
        raise Invalid(f"run.arm: unknown arm {arm!r}")
    if gran not in ARMS[arm]:
        raise Invalid(f"run.granularity: {gran!r} is not valid for {arm}")
    if run["b"] != ARMS[arm][gran]:
        raise Invalid(f"run.b: {arm} at {gran} is {ARMS[arm][gran]}, not {run['b']}")
    if run["scenario"] not in STATES:
        raise Invalid(f"run.scenario: unknown scenario {run['scenario']!r}")
    if run["store_state"] not in STATES[run["scenario"]]:
        raise Invalid(f"run.store_state: {run['scenario']} runs from {sorted(STATES[run['scenario']])}, "
                      f"not {run['store_state']!r}")
    if run["runtime"] not in ("containerd", "docker"):
        raise Invalid(f"run.runtime: {run['runtime']!r}")
    burst, gapped = run["scenario"] == "burst", run["scenario"] in GAPPED
    if (run["gap_s"] is None) == gapped or (run["replicas"] is None) == burst:
        raise Invalid("run: gap_s is set for churn only and replicas for burst only, else null")
    if any(v is not None and v <= 0 for v in (run["gap_s"], run["replicas"])):
        raise Invalid("run: gap_s and replicas must be positive, as hack/trace.py requires")
    if run["shaped_mbps"] is not None and run["shaped_mbps"] < 0:
        raise Invalid(f"run.shaped_mbps: {run['shaped_mbps']!r}; use null for an unshaped link")
    if arm in CONTAINERD_ONLY and run["runtime"] != "containerd":
        raise Invalid(f"run.runtime: {arm} runs on containerd only")
    if not run["nodes"]:
        raise Invalid("run.nodes: empty")
    for i, n in enumerate(run["nodes"]):
        _check(n, {"name": str, "cpus": "num", "memory_mib": "num"}, f"run.nodes[{i}]")
    pods = doc.get("pods")
    if not isinstance(pods, list) or not pods:
        raise Invalid("pods: missing or empty")
    for i, p in enumerate(pods):
        _check(p, POD_KEYS, f"pods[{i}]")
    _check(doc.get("cluster"), {k: "num?" for k in CLUSTER_KEYS}, "cluster")
    return doc


def load(paths):
    files = []
    for p in paths:
        files += sorted(glob.glob(os.path.join(p, "*.json"))) if os.path.isdir(p) else [p]
    docs, seen = [], {}
    for f in files:
        try:
            with open(f) as fh:
                d = validate(json.load(fh))
        except (OSError, ValueError, Invalid) as e:
            raise Invalid(f"{f}: {e}") from None
        key = (*_row(d), d["run"]["repetition"])
        if key in seen:
            # A redo next to the run it replaces would count twice.
            raise Invalid(f"{f}: same repetition as {seen[key]}")
        seen[key] = f
        docs.append(d)
    return docs


def _row(d):
    """The table row a run belongs to, in sort order."""
    r = d["run"]
    # 0 stands for a setting the scenario ignores (validate keeps it null):
    # sortable, and no real gap or replica count is 0.
    # -1 for an unshaped link sorts it first.
    return (r["cluster"], r["runtime"], r["scenario"], r["store_state"],
            -1 if r["shaped_mbps"] is None else r["shaped_mbps"], r["gap_s"] or 0, r["replicas"] or 0,
            B_ORDER.index(r["b"]), r["b"], r["arm"], r["granularity"] or "–")


def percentile(values, p):
    """Nearest-rank percentile: with few pods, p99 is the slowest pod."""
    v = sorted(values)
    return v[max(0, math.ceil(p / 100 * len(v)) - 1)]


def _cell(values, scale=1.0, digits=1):
    values = [v for v in values if v is not None]
    if not values:
        return "–"
    f = lambda x: f"{x / scale:.{digits}f}"
    med = f(statistics.median(values))
    return med if len(values) == 1 else f"{med} ({f(min(values))}–{f(max(values))})"


def _sum(pods, key):
    vals = [p[key] for p in pods]
    return None if any(v is None for v in vals) else sum(vals)


def _labels(key):
    c, rt, sc, st, mbps, gap, reps, _, b, arm, g = key
    return (f"| {c} | {rt} | {sc} | {st} | {'–' if mbps < 0 else f'{mbps:g}'} "
            f"| {f'{gap:g}' if gap else '–'} | {reps or '–'} | {b} | `{arm}` | {g} |")


ROW_HEAD = "| Cluster | Runtime | Scenario | Store | Shaped Mbps | Gap s | Replicas | B | Arm | Granularity |"


def table(docs):
    groups = {}
    for d in docs:
        groups.setdefault(_row(d), []).append(d)
    pods = ["| Runs | Failed pods | Ready p50 s | Ready p95 s | Ready p99 s | Origin MiB | Peer MiB |"]
    cluster = ["| Runs | " + " | ".join(CLUSTER_COLS.values()) + " |"]
    for key in sorted(groups):
        runs = groups[key]
        ready = [[p["ready_s"] for p in d["pods"]] for d in runs]
        failed = sum(r.count(None) for r in ready)
        # A run with a pod that never became ready has no ready-time percentiles.
        whole = [r for r in ready if None not in r]
        cols = [
            _cell([percentile(r, q) for r in whole]) for q in (50, 95, 99)
        ] + [
            _cell([_sum(d["pods"], k) for d in runs], 2**20) for k in ("bytes_origin", "bytes_peer")
        ]
        pods.append(f"{_labels(key)} {len(runs)} | {failed} | " + " | ".join(cols) + " |")
        cols = [
            _cell([d["cluster"][k] for d in runs], 2**20 if k.endswith("bytes") else 1,
                  1 if k.endswith("bytes") else 2)
            for k in CLUSTER_KEYS
        ]
        cluster.append(f"{_labels(key)} {len(runs)} | " + " | ".join(cols) + " |")
    out = []
    for head, *rows in (pods, cluster):
        cols = (ROW_HEAD + head[1:]).count("|") - 1
        out += [ROW_HEAD + head[1:], "|" + "---|" * cols, *rows, ""]
    return "\n".join(out)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("paths", nargs="+")
    p.add_argument("--out")
    a = p.parse_args(argv)
    try:
        docs = load(a.paths)
    except Invalid as e:
        print(f"results: {e}", file=sys.stderr)
        return 2
    if not docs:
        print("results: no result files", file=sys.stderr)
        return 2
    out = table(docs)
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(out)
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
