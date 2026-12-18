#!/usr/bin/env python3
"""Print a deterministic pod trace for a benchmark scenario as JSON.

    hack/trace.py SCENARIO --seed N [--workloads bench|ci] [--gap SECONDS]
                  [--replicas N]

SCENARIO is churn, sharing, unrelated or burst (spec.md section 6.3), or
dense, the incompressible churn control. The trace starts after the store
state is set up (#60): for every scenario but burst that state already holds
WORKLOADS[set]["seed"][SCENARIO] on one node, so the trace schedules only
what comes next. The output is a list of steps, {"at": seconds from start,
"pod": name, "label": catalog label}, in submission order. The seed only
draws the gaps between steps, so every arm replays the same labels in the
same order, and the same seed gives the same trace byte for byte.

Measured runs use the bench set (nix/workloads-bench.nix, the default). The
ci set (nix/workloads.nix) is for smoke tests only: its sharing pair (hello,
coreutils) is in NixOS system closures, so every node scores alike (spec.md
section 6.2), and its churn ladder is zero-filled, the compression best case.
Standard library only; run it with python3 -I.
"""

import argparse
import json
import random
import sys

# "seed" is what the store state deploys before the trace (#60), "trace" what
# the trace then schedules, "burst" the label a burst replicates.
WORKLOADS = {
    "bench": {
        "seed": {"churn": "nginx-old", "sharing": "nginx-next", "unrelated": "dense-v1",
                 "dense": "dense-v1"},
        # churn: a full rebuild, then a one-package bump.
        "trace": {"churn": ["nginx-prev", "nginx-next"], "sharing": ["curl-next", "redis-next"],
                  "unrelated": ["nginx-old"], "dense": ["dense-v2"]},
        "burst": "nginx-next",
    },
    "ci": {
        "seed": {"churn": "churn-v1", "sharing": "share-a", "unrelated": "unrelated-a"},
        "trace": {"churn": ["churn-v2", "churn-v3", "churn-v4"], "sharing": ["share-b"],
                  "unrelated": ["unrelated-b"]},
        "burst": "share-a",
    },
}


def trace(scenario, seed, gap=10.0, replicas=6, workloads="bench"):
    w = WORKLOADS[workloads]
    rng = random.Random(seed)
    if scenario == "burst":
        # Every replica at once: checks they spread instead of heating one node.
        labels, gaps = [w["burst"]] * replicas, [0.0] * replicas
    elif scenario in w["trace"]:
        labels = w["trace"][scenario]
        # Poisson arrivals with mean `gap`; the first pod starts at 0.
        gaps = [0.0] + [rng.expovariate(1 / gap) for _ in labels[1:]]
    else:
        raise ValueError(f"no scenario {scenario!r} in the {workloads} workloads")
    steps, at = [], 0.0
    for i, (label, g) in enumerate(zip(labels, gaps)):
        at += g
        steps.append({"at": round(at, 3), "pod": f"{scenario}-{seed}-{i}", "label": label})
    return steps


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("scenario", choices=["churn", "sharing", "unrelated", "dense", "burst"])
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--workloads", choices=list(WORKLOADS), default="bench")
    p.add_argument("--gap", type=float, default=10.0, help="mean seconds between pods")
    p.add_argument("--replicas", type=int, default=6, help="pods in a burst")
    a = p.parse_args(argv)
    if a.gap <= 0 or a.replicas < 1:
        p.error("--gap must be positive and --replicas at least 1")
    try:
        steps = trace(a.scenario, a.seed, a.gap, a.replicas, a.workloads)
    except ValueError as e:
        p.error(str(e))
    json.dump(steps, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
