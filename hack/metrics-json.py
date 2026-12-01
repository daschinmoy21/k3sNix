#!/usr/bin/env python3
"""Turn a suite's metrics TSV into metrics-<suite>.json (schema 1).

Each TSV line is NAME<TAB>VALUE<TAB>KIND<TAB>UNIT, as hack/e2e-k3d.sh's
record() writes it. VALUE "null" or "" means the run could not measure it.
The document format is described in docs/ci.md and read by
hack/compare-runs.py.

    hack/metrics-json.py --suite k3d [--note key=value]... IN.tsv OUT.json
"""

import argparse
import json
import os
import subprocess
import sys
import time

KINDS = {"exact", "size", "resource", "count", "time"}


def parse_value(raw):
    if raw in ("", "null"):
        return None
    try:
        return int(raw)
    except ValueError:
        return float(raw)


def read_tsv(path):
    metrics = {}
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) != 4:
                sys.exit(f"{path}:{n}: want 4 tab-separated fields, got {len(parts)}")
            name, value, kind, unit = parts
            if kind not in KINDS:
                sys.exit(f"{path}:{n}: kind {kind!r} is not one of {sorted(KINDS)}")
            try:
                metrics[name] = {"value": parse_value(value), "kind": kind, "unit": unit}
            except ValueError:
                sys.exit(f"{path}:{n}: value {value!r} is not a number")
    return metrics


def git_commit():
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
        return out.stdout.strip()
    except OSError:
        return ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", required=True)
    ap.add_argument("--note", action="append", default=[], help="key=value recorded under notes")
    ap.add_argument("tsv")
    ap.add_argument("out")
    args = ap.parse_args()

    notes = {}
    for note in args.note:
        key, _, value = note.partition("=")
        notes[key] = value
    uname = os.uname()
    doc = {
        "schema": 1,
        "suite": args.suite,
        "commit": os.environ.get("GITHUB_SHA") or git_commit(),
        "ref": os.environ.get("GITHUB_REF", ""),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runner": {
            "os": uname.sysname,
            "machine": uname.machine,
            "cpus": os.cpu_count(),
            "ci": bool(os.environ.get("CI")),
        },
        "notes": notes,
        "metrics": read_tsv(args.tsv),
    }
    with open(args.out, "w") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    print(f"== wrote {len(doc['metrics'])} metrics to {args.out}")


if __name__ == "__main__":
    main()
