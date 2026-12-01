"""Write the bench manifests and summary.json; see closures-bench.nix."""

import json
import os
import re
import sys

attrs_file, gzip_file, out = sys.argv[1:4]
with open(attrs_file) as f:
    attrs = json.load(f)
scenarios = json.loads(attrs["scenarios"])
labels = sorted(attrs["roots"])

name_re = re.compile(r"^/nix/store/[a-z0-9]{32}-(.+)$")


def store_name(path):
    return name_re.match(path).group(1)


manifests = {}
for label in labels:
    root = attrs["exportReferencesGraph"][label][0]
    paths = sorted(
        (
            {
                "path": p["path"],
                "narSize": p["narSize"],
                "narHash": p["narHash"],
                "references": p.get("references") or [],
            }
            for p in attrs[label]
        ),
        key=lambda p: p["path"],
    )
    m = {"label": label, "root": root, "paths": paths}
    manifests[label] = m
    with open(os.path.join(out, "manifests", label + ".json"), "w") as f:
        json.dump(m, f, separators=(",", ":"))

summary = {
    "labels": {
        label: {
            "root": m["root"],
            "pathCount": len(m["paths"]),
            "bytes": sum(p["narSize"] for p in m["paths"]),
        }
        for label, m in manifests.items()
    },
    "scenarios": {},
    "gzip": {},
}

for s in scenarios:
    have = set()
    for h in s["have"]:
        have.update(p["path"] for p in manifests[h]["paths"])
    want = manifests[s["want"]]["paths"]
    missing = [p for p in want if p["path"] not in have]
    shared = [p for p in want if p["path"] in have]
    total = sum(p["narSize"] for p in want)
    transfer = sum(p["narSize"] for p in missing)
    summary["scenarios"][s["name"]] = {
        "have": s["have"],
        "want": s["want"],
        "totalPaths": len(want),
        "totalBytes": total,
        "missingPaths": len(missing),
        "transferBytes": transfer,
        "transferPct": round(100.0 * transfer / total, 2),
        "missing": sorted(store_name(p["path"]) for p in missing),
        "shared": sorted(store_name(p["path"]) for p in shared),
    }

with open(gzip_file) as f:
    for line in f:
        blob, raw, gz = line.split()
        summary["gzip"][blob] = {"bytes": int(raw), "gzipBytes": int(gz), "ratio": round(int(gz) / int(raw), 4)}

with open(os.path.join(out, "summary.json"), "w") as f:
    json.dump(summary, f, indent=2, sort_keys=True)
    f.write("\n")

# The checks that keep each scenario honest.
fail = []
sc = summary["scenarios"]
if sc["nginx-rebuild"]["missingPaths"] != sc["nginx-rebuild"]["totalPaths"]:
    fail.append("nginx-rebuild: the old and new nginx closures share paths; the pins no longer model a mass rebuild")
u = sc["nginx-update"]
if not (1 <= u["missingPaths"] <= 3 and 0 < u["transferPct"] < 10):
    fail.append(f"nginx-update: {u['missingPaths']} paths, {u['transferPct']}%; want a point release (1-3 paths, under 10%)")
shared = " ".join(sc["curl-after-nginx"]["shared"])
for lib in ("glibc-", "libidn2-"):
    if lib not in shared:
        fail.append(f"curl-after-nginx: curl and nginx share no {lib}*")
d = sc["dense-update"]
if d["missingPaths"] < 2 or d["transferPct"] >= 50:
    fail.append(f"dense-update: {d['missingPaths']} paths, {d['transferPct']}%")
for blob, g in summary["gzip"].items():
    if g["ratio"] < 0.99:
        fail.append(f"{blob}: gzip ratio {g['ratio']}, want incompressible (>= 0.99)")
if not summary["gzip"]:
    fail.append("no dense blobs measured")

for label, s in summary["labels"].items():
    print(f"{label:12s} {s['pathCount']:4d} paths {s['bytes'] / 1048576:9.2f} MiB")
for name, s in sc.items():
    print(f"{name:24s} transfer {s['transferBytes']:>11,d} B of {s['totalBytes']:>11,d} ({s['transferPct']}%), {s['missingPaths']}/{s['totalPaths']} paths")
if fail:
    for f in fail:
        print("FAIL:", f, file=sys.stderr)
    sys.exit(1)
