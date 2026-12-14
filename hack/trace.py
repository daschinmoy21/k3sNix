#!/usr/bin/env python3
"""Print a deterministic pod trace for a benchmark scenario as JSON.

    hack/trace.py SCENARIO --seed N [--gap SECONDS] [--replicas N]

SCENARIO is churn, sharing, unrelated or burst (spec.md section 6.3). The
trace starts after the store state is set up (#60): for churn, sharing and
unrelated that state already holds SEED[SCENARIO] (a real v1 deploy, or
share-a, or unrelated-a on one node), so the trace schedules only what
comes next. The output is a list of steps, {"at": seconds from start,
"pod": name, "label": catalog label}, in submission order. The seed only draws the gaps between
steps, so every arm replays the same labels in the same order, and the same
seed gives the same trace byte for byte. Standard library only; run it with
python3 -I.
"""

import argparse
import json
import random
import sys

# Labels from nix/closures.nix. SEED is what the store state deploys before
# the trace (#60); SCENARIOS is what the trace then schedules.
SEED = {"churn": "churn-v1", "sharing": "share-a", "unrelated": "unrelated-a"}
SCENARIOS = {
    "churn": ["churn-v2", "churn-v3", "churn-v4"],
    "sharing": ["share-b"],
    "unrelated": ["unrelated-b"],
}
BURST_LABEL = "share-a"


def trace(scenario, seed, gap=10.0, replicas=6):
    rng = random.Random(seed)
    if scenario == "burst":
        # Every replica at once: checks they spread instead of heating one node.
        labels, gaps = [BURST_LABEL] * replicas, [0.0] * replicas
    elif scenario in SCENARIOS:
        labels = SCENARIOS[scenario]
        # Poisson arrivals with mean `gap`; the first pod starts at 0.
        gaps = [0.0] + [rng.expovariate(1 / gap) for _ in labels[1:]]
    else:
        raise ValueError(f"unknown scenario {scenario!r}")
    steps, at = [], 0.0
    for i, (label, g) in enumerate(zip(labels, gaps)):
        at += g
        steps.append({"at": round(at, 3), "pod": f"{scenario}-{seed}-{i}", "label": label})
    return steps


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("scenario", choices=[*SCENARIOS, "burst"])
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--gap", type=float, default=10.0, help="mean seconds between pods")
    p.add_argument("--replicas", type=int, default=6, help="pods in a burst")
    a = p.parse_args(argv)
    if a.gap <= 0 or a.replicas < 1:
        p.error("--gap must be positive and --replicas at least 1")
    json.dump(trace(a.scenario, a.seed, a.gap, a.replicas), sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
