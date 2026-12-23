#!/usr/bin/env python3
"""Would the extender place pods differently by gzip sizes than by NAR sizes (#125)?

    hack/score_sizes.py MANIFESTS_DIR NAR_GZIP.json

MANIFESTS_DIR holds the catalog; NAR_GZIP.json is `k3snix-bench nar-gzip
-manifests MANIFESTS_DIR`. For every closure, compares every pair of nodes
that hold up to three of the other closures, and counts the pairs whose
order changes, by missing bytes and by the held-share score. Exit status 1
if any does. It also counts the nodes whose score itself changes: the
scheduler adds other plugins' scores, so a point can matter where the order
does not change. Standard library only; run it with python3 -I.
"""

import glob
import itertools
import json
import os
import sys


def score(missing, total):
    """internal/extender Score with -scale-bytes=0 and no load factor."""
    return int(10 * (1 - missing / total) + 0.5)


def order(a, b):
    return (a > b) - (a < b)


def compare(closures, gzip, most=3):
    """(node pairs, pairs whose missing bytes reverse, pairs whose scores
    order differently or tie under one size only, nodes, nodes whose score
    changes). closures is {label: {path: NAR size}}, gzip {path: gzip size}."""
    pairs = reversed_ = rescored = states = changed = 0
    for label, paths in closures.items():
        others = sorted(set(closures) - {label})
        nodes = set()
        for n in range(most + 1):
            for held in itertools.combinations(others, n):
                have = set().union(*(closures[h] for h in held))
                nodes.add(frozenset(p for p in paths if p not in have))
        total = sum(paths.values()), sum(gzip[p] for p in paths)
        sizes = [(sum(paths[p] for p in m), sum(gzip[p] for p in m)) for m in nodes]
        scores = [(score(m[0], total[0]), score(m[1], total[1])) for m in sizes]
        states += len(scores)
        changed += sum(nar != gz for nar, gz in scores)
        for (a, sa), (b, sb) in itertools.combinations(zip(sizes, scores), 2):
            pairs += 1
            reversed_ += order(a[0], b[0]) * order(a[1], b[1]) < 0
            rescored += order(sa[0], sb[0]) != order(sa[1], sb[1])
    return pairs, reversed_, rescored, states, changed


def main(manifests, sizes):
    closures = {}
    for f in glob.glob(os.path.join(manifests, "*.json")):
        with open(f) as fh:
            m = json.load(fh)
        closures[m["label"]] = {p["path"]: p["narSize"] for p in m["paths"]}
    if len(closures) < 2:
        raise SystemExit(f"{manifests}: {len(closures)} closure manifests, nothing to compare")
    with open(sizes) as fh:
        gzip = json.load(fh)
    for label, paths in sorted(closures.items()):
        nar, gz = sum(paths.values()), sum(gzip[p] for p in paths)
        print(f"{label}: {nar / 1e6:.2f} MB NAR, {gz / 1e6:.2f} MB gzip")
    pairs, reversed_, rescored, states, changed = compare(closures, gzip)
    print(f"{pairs} node pairs: {reversed_} reversed by missing bytes, {rescored} ordered differently by score")
    print(f"{states} nodes: {changed} with another score")
    return 1 if reversed_ or rescored else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
