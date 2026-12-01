#!/usr/bin/env python3
"""Tests for hack/compare-runs.py and hack/metrics-json.py.

    python3 -I hack/compare_runs_test.py
"""

import atexit
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))


def load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cr = load_module("compare_runs", "compare-runs.py")

THRESHOLDS = os.path.join(HERE, "metrics-thresholds.toml")


def doc(metrics, suite="k3d", commit="abcdef1234"):
    return {
        "schema": 1,
        "suite": suite,
        "commit": commit,
        "runner": {"cpus": 4, "machine": "x86_64"},
        "metrics": {k: {"value": v, "kind": kind, "unit": unit} for k, (v, kind, unit) in metrics.items()},
    }


class Run:
    def __init__(self, base, head):
        root = tempfile.mkdtemp()
        atexit.register(shutil.rmtree, root, True)
        self.base = os.path.join(root, "base")
        self.head = os.path.join(root, "head")
        for d, m in ((self.base, base), (self.head, head)):
            os.makedirs(d)
            if m is not None:
                with open(os.path.join(d, "metrics-k3d.json"), "w") as f:
                    json.dump(doc(m), f)

    def __call__(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cr.main(["--base", self.base, "--head", self.head, "--thresholds", THRESHOLDS, *extra])
        return code, out.getvalue()


class JudgeTest(unittest.TestCase):
    lim = {"warn_pct": 10, "fail_pct": 50, "min_abs": 100}

    def test_exact_any_change_fails(self):
        self.assertEqual(cr.judge(100, 101, "exact", {"fail_any_change": True}), "fail")
        self.assertEqual(cr.judge(100, 99, "exact", {"fail_any_change": True}), "fail")
        self.assertEqual(cr.judge(100, 100, "exact", {"fail_any_change": True}), "ok")

    def test_resource_bands(self):
        self.assertEqual(cr.judge(10000, 10500, "resource", self.lim), "ok")
        self.assertEqual(cr.judge(10000, 12000, "resource", self.lim), "warn")
        self.assertEqual(cr.judge(10000, 16000, "resource", self.lim), "fail")
        self.assertEqual(cr.judge(10000, 5000, "resource", self.lim), "improved")

    def test_min_abs_is_noise(self):
        self.assertEqual(cr.judge(100, 190, "resource", self.lim), "ok")

    def test_zero_base(self):
        self.assertEqual(cr.judge(0, 0, "count", {"warn_abs": 2, "fail_abs": 20}), "ok")
        self.assertEqual(cr.judge(0, 30, "count", {"warn_abs": 2, "fail_abs": 20}), "fail")
        self.assertEqual(cr.judge(0, 3, "count", {"warn_abs": 2, "fail_abs": 20}), "warn")

    def test_time_never_fails(self):
        self.assertEqual(cr.judge(100, 1000, "time", {"warn_pct": 25}), "warn")

    def test_new_removed_missing(self):
        self.assertEqual(cr.judge(None, 5, "size", {}), "new")
        self.assertEqual(cr.judge(5, None, "size", {}), "removed")
        self.assertEqual(cr.judge(None, None, "size", {}), "missing")


class ReportTest(unittest.TestCase):
    base = {
        "fetch_bytes": (1000, "exact", "bytes"),
        "agent_resident_bytes_max": (20 << 20, "resource", "bytes"),
        "image_k3snix_dev_bytes": (40 << 20, "size", "bytes"),
        "agent_goroutines_max": (12, "count", "goroutines"),
        "suite_seconds": (600, "time", "seconds"),
    }

    def test_identical_runs_pass(self):
        code, md = Run(self.base, self.base)()
        self.assertEqual(code, 0, md)
        self.assertTrue(md.startswith(cr.MARKER))
        self.assertIn("✅ no regressions", md)
        self.assertIn("| `fetch_bytes` | 1,000 | 1,000 | 0 | 0% | ✅ |", md)

    def test_exact_change_fails(self):
        head = dict(self.base, fetch_bytes=(1001, "exact", "bytes"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 1)
        self.assertIn("❌ 1 regression", md)
        self.assertIn("| `fetch_bytes` | 1,000 | 1,001 | +1 | +0.1% | ❌ |", md)

    def test_allow_regressions(self):
        head = dict(self.base, fetch_bytes=(1001, "exact", "bytes"))
        code, md = Run(self.base, head)("--allow-regressions")
        self.assertEqual(code, 0)
        self.assertIn("expected-metrics-change", md)

    def test_memory_growth_warns_then_fails(self):
        head = dict(self.base, agent_resident_bytes_max=(24 << 20, "resource", "bytes"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 0, md)
        self.assertIn("⚠️ 1 warning", md)
        head = dict(self.base, agent_resident_bytes_max=(40 << 20, "resource", "bytes"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 1, md)

    def test_image_growth_fails(self):
        head = dict(self.base, image_k3snix_dev_bytes=(45 << 20, "size", "bytes"))
        code, _ = Run(self.base, head)()
        self.assertEqual(code, 1)

    def test_goroutine_leak_fails(self):
        head = dict(self.base, agent_goroutines_max=(40, "count", "goroutines"))
        code, _ = Run(self.base, head)()
        self.assertEqual(code, 1)

    def test_slow_run_only_warns(self):
        head = dict(self.base, suite_seconds=(1800, "time", "seconds"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 0)
        self.assertIn("⚠️", md)

    def test_improvement_reported(self):
        head = dict(self.base, agent_resident_bytes_max=(10 << 20, "resource", "bytes"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 0)
        self.assertIn("🟢 1 improvement", md)

    def test_removed_metric_warns(self):
        head = {k: v for k, v in self.base.items() if k != "suite_seconds"}
        code, md = Run(self.base, head)()
        self.assertEqual(code, 0)
        self.assertIn("⚠️ 1 warning", md)

    def test_null_values_render(self):
        head = dict(self.base, agent_resident_bytes_max=(None, "resource", "bytes"))
        code, md = Run(self.base, head)()
        self.assertEqual(code, 0)
        self.assertIn("—", md)

    def test_no_baseline_lists_head(self):
        code, md = Run(None, self.base)()
        self.assertEqual(code, 0)
        self.assertIn("No baseline from main yet", md)
        self.assertIn("| `fetch_bytes` | 1,000 |", md)

    def test_missing_head_is_an_error(self):
        code, _ = Run(self.base, None)()
        self.assertEqual(code, 2)

    def test_per_metric_override(self):
        # agent_cpu_seconds_total ignores growth under 1 s.
        base = {"agent_cpu_seconds_total": (2.0, "resource", "seconds")}
        head = {"agent_cpu_seconds_total": (2.9, "resource", "seconds")}
        code, md = Run(base, head)()
        self.assertEqual(code, 0, md)
        self.assertIn("✅ no regressions", md)


class SuiteScopeTest(unittest.TestCase):
    def test_base_suites_missing_from_head_are_ignored(self):
        root = tempfile.mkdtemp()
        atexit.register(shutil.rmtree, root, True)
        base, head = os.path.join(root, "base"), os.path.join(root, "head")
        os.makedirs(base)
        os.makedirs(head)
        m = {"fetch_bytes": (1000, "exact", "bytes")}
        for suite in ("k3d", "bench"):
            with open(os.path.join(base, f"metrics-{suite}.json"), "w") as f:
                json.dump(doc(m, suite=suite), f)
        with open(os.path.join(head, "metrics-k3d.json"), "w") as f:
            json.dump(doc(m, suite="k3d"), f)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cr.main(["--base", base, "--head", head, "--thresholds", THRESHOLDS])
        md = out.getvalue()
        self.assertEqual(code, 0, md)
        self.assertIn("✅ no regressions", md)
        self.assertNotIn("bench", md)

    def test_suite_only_in_head_has_no_baseline(self):
        root = tempfile.mkdtemp()
        atexit.register(shutil.rmtree, root, True)
        base, head = os.path.join(root, "base"), os.path.join(root, "head")
        os.makedirs(base)
        os.makedirs(head)
        with open(os.path.join(base, "metrics-k3d.json"), "w") as f:
            json.dump(doc({"a": (1, "exact", "bytes")}, suite="k3d"), f)
        with open(os.path.join(head, "metrics-bench.json"), "w") as f:
            json.dump(doc({"b": (2, "exact", "bytes")}, suite="bench"), f)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cr.main(["--base", base, "--head", head, "--thresholds", THRESHOLDS])
        self.assertEqual(code, 0)
        self.assertIn("No baseline from main yet", out.getvalue())


class MetricsJsonTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            tsv, out = os.path.join(d, "m.tsv"), os.path.join(d, "metrics-k3d.json")
            with open(tsv, "w") as f:
                f.write("a\t1\texact\tbytes\nb\tnull\tresource\tbytes\nc\t1.5\ttime\tseconds\n")
            subprocess.run([sys.executable, "-I", os.path.join(HERE, "metrics-json.py"),
                            "--suite", "k3d", "--note", "x=1", tsv, out], check=True, capture_output=True)
            with open(out) as f:
                got = json.load(f)
            self.assertEqual(got["schema"], 1)
            self.assertEqual(got["notes"], {"x": "1"})
            self.assertEqual(got["metrics"]["a"], {"value": 1, "kind": "exact", "unit": "bytes"})
            self.assertIsNone(got["metrics"]["b"]["value"])
            self.assertEqual(got["metrics"]["c"]["value"], 1.5)

    def test_bad_kind_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            tsv = os.path.join(d, "m.tsv")
            with open(tsv, "w") as f:
                f.write("a\t1\tbogus\tbytes\n")
            r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "metrics-json.py"),
                                "--suite", "k3d", tsv, os.path.join(d, "o.json")], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("bogus", r.stderr)


if __name__ == "__main__":
    unittest.main()
