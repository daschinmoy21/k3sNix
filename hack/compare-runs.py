#!/usr/bin/env python3
"""Compare two sets of k3snix metrics and render a markdown report.

    hack/compare-runs.py [--base PATH] --head PATH [--thresholds TOML]
                         [--out FILE] [--allow-regressions]

PATH is a metrics-<suite>.json file or a directory holding several. Only
suites present in --head are compared. With no --base, or a base without
metrics for those suites, the report lists the head values only. The exit status is 1 when a metric regressed past its fail limit,
unless --allow-regressions is given; 2 on bad input.

The first line of the report is the marker CI uses to find and update its
own PR comment. Standard library only; run it with python3 -I.
"""

import argparse
import glob
import json
import math
import os
import sys
import tomllib

MARKER = "<!-- k3snix-metrics -->"
KIND_ORDER = ["exact", "size", "resource", "count", "time"]
KIND_TITLES = {
    "exact": "Data plane and placement (must not change)",
    "size": "Image and binary sizes",
    "resource": "Memory and CPU",
    "count": "Goroutines and file descriptors",
    "time": "Wall time (warning only)",
}
STATUS_ICON = {
    "ok": "✅",
    "improved": "🟢",
    "warn": "⚠️",
    "fail": "❌",
    "new": "🆕",
    "removed": "⚠️",
    "missing": "➖",
}


def load(path):
    """Return {"<suite>/<name>": metric} plus the documents read."""
    if path is None:
        return {}, []
    files = [path] if os.path.isfile(path) else sorted(glob.glob(os.path.join(path, "**", "metrics-*.json"), recursive=True))
    metrics, docs = {}, []
    for f in files:
        with open(f) as fh:
            doc = json.load(fh)
        if doc.get("schema") != 1:
            raise ValueError(f"{f}: schema {doc.get('schema')!r}, want 1")
        docs.append(doc)
        for name, m in doc["metrics"].items():
            metrics[f"{doc['suite']}/{name}"] = m
    return metrics, docs


def limits_for(thresholds, key, kind):
    lim = dict(thresholds.get("kinds", {}).get(kind, {}))
    lim.update(thresholds.get("metrics", {}).get(key, {}))
    return lim


def judge(base, head, kind, lim):
    """Status of one metric: ok, improved, warn, fail, new, removed, missing."""
    if base is None and head is None:
        return "missing"
    if base is None:
        return "new"
    if head is None:
        return "removed"
    delta = head - base
    if kind == "exact":
        if delta != 0 and lim.get("fail_any_change", True):
            return "fail"
        return "ok"
    if abs(delta) < lim.get("min_abs", 0):
        return "ok"
    pct = math.inf if base == 0 else 100.0 * delta / abs(base)

    def over(prefix):
        p, a = lim.get(prefix + "_pct"), lim.get(prefix + "_abs")
        return (p is not None and pct > p) or (a is not None and delta > a)

    if over("fail"):
        return "fail"
    if over("warn"):
        return "warn"
    p, a = lim.get("warn_pct"), lim.get("warn_abs")
    if (p is not None and -pct > p) or (a is not None and -delta > a):
        return "improved"
    return "ok"


def human(value, unit, exact=False):
    if value is None:
        return "—"
    if unit == "bytes" and not exact and abs(value) >= 1024:
        for suffix in ("KiB", "MiB", "GiB", "TiB"):
            value /= 1024.0
            if abs(value) < 1024:
                return f"{value:.2f} {suffix}"
        return f"{value:.2f} PiB"
    if isinstance(value, float):
        return f"{value:,.3f}"
    return f"{value:,}"


def signed(value, unit, exact):
    if value is None:
        return "—"
    if value == 0:
        return "0"
    s = human(abs(value), unit, exact)
    return ("+" if value > 0 else "−") + s


def compare(base_metrics, head_metrics, thresholds):
    rows = []
    for key in sorted(set(base_metrics) | set(head_metrics)):
        b, h = base_metrics.get(key), head_metrics.get(key)
        ref = h or b
        kind, unit = ref.get("kind", "resource"), ref.get("unit", "")
        bv = b.get("value") if b else None
        hv = h.get("value") if h else None
        status = judge(bv, hv, kind, limits_for(thresholds, key, kind))
        rows.append({"key": key, "kind": kind, "unit": unit, "base": bv, "head": hv, "status": status})
    return rows


def render(rows, base_docs, head_docs, allowed):
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in STATUS_ICON}
    have_base = bool(base_docs)
    out = [MARKER, "## k3snix e2e metrics: PR vs main" if have_base else "## k3snix e2e metrics"]
    commit = lambda docs: ", ".join(sorted({d.get("commit", "")[:7] for d in docs if d.get("commit")})) or "?"
    if have_base:
        parts = []
        if counts["fail"]:
            parts.append(f"❌ {counts['fail']} regression{'s' if counts['fail'] != 1 else ''}")
        if counts["warn"] + counts["removed"]:
            n = counts["warn"] + counts["removed"]
            parts.append(f"⚠️ {n} warning{'s' if n != 1 else ''}")
        if counts["improved"]:
            parts.append(f"🟢 {counts['improved']} improvement{'s' if counts['improved'] != 1 else ''}")
        headline = " · ".join(parts) or "✅ no regressions"
        out.append(f"**{headline}** — PR `{commit(head_docs)}` against main `{commit(base_docs)}`.")
        if counts["fail"] and allowed:
            out.append("")
            out.append("> Labelled `expected-metrics-change`: the regressions above are reported but do not fail the check.")
    else:
        out.append(f"No baseline from main yet, so this lists PR `{commit(head_docs)}` only.")
    out.append("")

    for suite in sorted({r["key"].split("/", 1)[0] for r in rows}):
        for kind in KIND_ORDER + sorted({r["kind"] for r in rows} - set(KIND_ORDER)):
            group = [r for r in rows if r["kind"] == kind and r["key"].startswith(suite + "/")]
            if not group:
                continue
            out.append(f"### {suite} · {KIND_TITLES.get(kind, kind)}")
            out.append("")
            exact = kind == "exact"
            if have_base:
                out.append("| Metric | main | PR | Δ | Δ% | |")
                out.append("|---|---:|---:|---:|---:|:-:|")
            else:
                out.append("| Metric | PR |")
                out.append("|---|---:|")
            # Problems first, then the rest in name order.
            rank = {"fail": 0, "warn": 1, "removed": 2, "new": 3, "improved": 4, "ok": 5, "missing": 6}
            for r in sorted(group, key=lambda r: (rank[r["status"]], r["key"])):
                name = r["key"].split("/", 1)[1]
                if not have_base:
                    out.append(f"| `{name}` | {human(r['head'], r['unit'], exact)} |")
                    continue
                delta = pct = None
                if r["base"] is not None and r["head"] is not None:
                    delta = r["head"] - r["base"]
                    if r["base"] != 0:
                        pct = 100.0 * delta / abs(r["base"])
                pct_s = "—" if pct is None else ("0%" if pct == 0 else f"{pct:+.1f}%")
                out.append(
                    f"| `{name}` | {human(r['base'], r['unit'], exact)} | {human(r['head'], r['unit'], exact)} "
                    f"| {signed(delta, r['unit'], exact)} | {pct_s} | {STATUS_ICON[r['status']]} |"
                )
            out.append("")

    runner = lambda docs: ", ".join(sorted({f"{d['runner'].get('cpus')} CPU {d['runner'].get('machine')}" for d in docs if d.get("runner")}))
    out.append("<details><summary>About this report</summary>")
    out.append("")
    out.append("Exact metrics are byte counters and placement decisions from the e2e run; any change fails. "
               "Sizes, memory, CPU and counts fail past the limits in `hack/metrics-thresholds.toml`; "
               "wall time only warns. Memory and CPU come from shared CI runners, so small moves are noise. "
               "If a change is intended, add the `expected-metrics-change` label.")
    out.append("")
    if have_base:
        out.append(f"Runners: main {runner(base_docs) or '?'}; PR {runner(head_docs) or '?'}.")
    out.append("Reproduce: `nix develop -c hack/test k3d` writes the same metrics with `K3SNIX_E2E_ARTIFACTS=<dir>`, "
               "then `hack/compare-runs.py --base <main dir> --head <pr dir>`.")
    out.append("")
    out.append("</details>")
    return "\n".join(out) + "\n", counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base")
    ap.add_argument("--head", required=True)
    ap.add_argument("--thresholds", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "metrics-thresholds.toml"))
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    ap.add_argument("--allow-regressions", action="store_true", help="report regressions but exit 0")
    args = ap.parse_args(argv)

    try:
        with open(args.thresholds, "rb") as f:
            thresholds = tomllib.load(f)
        base, base_docs = load(args.base) if args.base and os.path.exists(args.base) else ({}, [])
        head, head_docs = load(args.head)
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as e:
        print(f"compare-runs: {e}", file=sys.stderr)
        return 2
    if not head_docs:
        print(f"compare-runs: no metrics-*.json under {args.head}", file=sys.stderr)
        return 2

    # Only suites this run measured are compared: a PR whose paths ran k3d
    # alone must not report main's bench metrics as removed.
    head_suites = {d["suite"] for d in head_docs}
    base_docs = [d for d in base_docs if d["suite"] in head_suites]
    base = {k: v for k, v in base.items() if k.split("/", 1)[0] in head_suites}
    rows = compare(base, head, thresholds) if base_docs else compare({}, head, thresholds)
    if not base_docs:
        for r in rows:
            r["status"] = "ok"
    text, counts = render(rows, base_docs, head_docs, args.allow_regressions)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 1 if counts["fail"] and base_docs and not args.allow_regressions else 0


if __name__ == "__main__":
    sys.exit(main())
