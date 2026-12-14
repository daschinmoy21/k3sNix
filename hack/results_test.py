#!/usr/bin/env python3
"""Tests for hack/results.py and hack/trace.py.

    python3 -I hack/results_test.py
"""

import copy
import importlib.util
import json
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


res = load_module("results", "results.py")
tr = load_module("trace", "trace.py")


def result(arm="k3snix", b="B5", granularity=None, runtime="containerd",
           repetition=1, ready=(1.0, 2.0, 3.0), origin=1048576, scenario="churn", gap=10):
    return {
        "schema": "k3snix-result/1",
        "run": {
            "cluster": "local", "nodes": [{"name": "w1", "cpus": 2, "memory_mib": 2048}],
            "rtt_ms": 0.3, "bandwidth_mbps": 1000, "runtime": runtime, "arm": arm,
            "b": b, "granularity": granularity, "scenario": scenario,
            "store_state": {"churn": "skew", "burst": "cold"}.get(scenario, "warm"),
            "shaped_mbps": None,
            "gap_s": gap if scenario == "churn" else None,
            "replicas": len(ready) if scenario == "burst" else None,
            "repetition": repetition, "seed": 7, "commit": "abc1234",
        },
        "pods": [
            {"name": f"p{i}", "label": "churn-v1", "node": "w1", "ready_s": r,
             "scheduling_s": 0.01, "download_s": None, "bytes_origin": origin,
             "bytes_peer": 0, "local_hits": 3}
            for i, r in enumerate(ready)
        ],
        "cluster": {k: None for k in res.CLUSTER_KEYS},
    }


class Validate(unittest.TestCase):
    def test_valid(self):
        res.validate(result())
        res.validate(result("vanilla", "B0", "coarse", "docker"))

    def bad(self, doc, msg):
        with self.assertRaisesRegex(res.Invalid, msg):
            res.validate(doc)

    def test_b_must_match_arm_and_granularity(self):
        self.bad(result("vanilla", "B0", "fine"), "is B1")
        self.bad(result("k3snix", "B5", "fine"), "not valid for k3snix")
        self.bad(result("lrscheduler", "B2", None), "not valid for lrscheduler")

    def test_containerd_only_arms(self):
        self.bad(result("lrscheduler-p2p", "B3", "fine", "docker"), "containerd only")
        self.bad(result("k3snix-snapshotter", "B5s", None, "docker"), "containerd only")

    def test_missing_and_bad_values(self):
        d = result()
        del d["run"]["commit"]
        self.bad(d, "missing commit")
        d = result()
        d["pods"][0]["ready_s"] = "slow"
        self.bad(d, r"pods\[0\].ready_s")
        d = result("vanilla", "B1", ["fine"])
        self.bad(d, "granularity: bad value")
        d = result()
        d["run"]["repetition"] = True
        self.bad(d, "repetition")
        d = result()
        d["pods"] = []
        self.bad(d, "pods")
        d = result()
        d["schema"] = "k3snix-result/2"
        self.bad(d, "schema")


def pod_rows(docs):
    """The data rows of the first (per-pod) table."""
    return res.table(docs).split("\n\n")[0].splitlines()[2:]


class Table(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        self.assertEqual(res.percentile([3, 1, 2], 50), 2)
        self.assertEqual(res.percentile([3, 1, 2], 99), 3)
        self.assertEqual(res.percentile([5], 95), 5)

    def test_groups_repetitions_with_median_and_range(self):
        docs = [
            result(repetition=1, ready=(1, 2, 3)),
            result(repetition=2, ready=(3, 4, 5), origin=3 * 1048576),
            result(repetition=3, ready=(2, 3, 9)),
            result("vanilla", "B1", "fine", ready=(10,)),
        ]
        rows = pod_rows(docs)
        # Sorted by B within one cluster, runtime and scenario: B1 before B5.
        self.assertIn("| B1 | `vanilla` | fine | 1 | 0 | 10.0 |", rows[0])
        # Per-run p50 is 2, 4, 3: median 3, range 2–4. Origin MiB per run
        # (3 pods each) is 3, 9, 3.
        self.assertEqual(
            rows[1],
            "| local | containerd | churn | skew | – | 10 | – | B5 | `k3snix` | – | 3 | 0 | 3.0 (2.0–4.0) "
            "| 5.0 (3.0–9.0) | 5.0 (3.0–9.0) | 3.0 (3.0–9.0) | 0.0 (0.0–0.0) |",
        )

    def test_failed_pods_are_counted_not_timed(self):
        failed = result(repetition=2, ready=(1, None, 100))
        rows = pod_rows([result(ready=(1, 2, 3)), failed])
        # Runs 2, one failed pod; ready times come from the whole run only.
        self.assertIn("| 2 | 1 | 2.0 | 3.0 | 3.0 |", rows[0])
        rows = pod_rows([failed])
        self.assertIn("| 1 | 1 | – | – | – |", rows[0])

    def test_trace_settings_split_rows(self):
        rows = pod_rows([result(gap=10), result(gap=30)])
        self.assertEqual(len(rows), 2)
        rows = pod_rows([result(scenario="burst", ready=(1,) * 6),
                         result(scenario="burst", ready=(1,) * 12)])
        self.assertEqual([r.split(" | ")[5:7] for r in rows], [["–", "6"], ["–", "12"]])

    def test_store_state_and_shaping_split_rows(self):
        docs = [result(scenario="burst") for _ in range(4)]
        docs[1]["run"]["store_state"] = "warm"
        docs[2]["run"]["shaped_mbps"] = 30
        docs[3]["run"]["shaped_mbps"] = 5
        rows = pod_rows(docs)
        # Unshaped first, then by bandwidth; warm after cold.
        self.assertEqual([r.split(" | ")[3:5] for r in rows],
                         [["cold", "–"], ["cold", "5"], ["cold", "30"], ["warm", "–"]])

    def test_unscheduled_pod_and_cluster_table(self):
        d = result(ready=(1, None))
        d["pods"][1]["node"] = None
        d["cluster"]["cache_hit_ratio"] = 0.5
        d["cluster"]["fetched_bytes"] = 2 * 1048576
        pods, cluster = res.table([res.validate(d)]).split("\n\n")[:2]
        self.assertIn("| 1 | 1 | – | – | – |", pods)
        head, _, row = cluster.splitlines()
        self.assertIn("| Runs | Predicted MiB | Fetched MiB | Cache hit |", head)
        self.assertTrue(row.endswith("| 1 | – | 2.0 | 0.50 | – | – | – | – |"), row)

    def test_ignored_trace_setting_must_be_null(self):
        d = result()
        d["run"]["replicas"] = 6
        with self.assertRaisesRegex(res.Invalid, "churn only"):
            res.validate(d)
        d = result(scenario="burst")
        d["run"]["gap_s"] = 10
        with self.assertRaisesRegex(res.Invalid, "churn only"):
            res.validate(d)
        # A one-pod trace has no gaps.
        d = result(scenario="sharing")
        d["run"]["gap_s"] = 10
        with self.assertRaisesRegex(res.Invalid, "churn only"):
            res.validate(d)
        res.validate(result(scenario="sharing"))

    def test_store_state_must_fit_the_scenario(self):
        for scenario, state in (("churn", "cold"), ("sharing", "skew"), ("burst", "skew")):
            d = result(scenario=scenario)
            d["run"]["store_state"] = state
            with self.assertRaisesRegex(res.Invalid, "store_state"):
                res.validate(d)
        d = result()
        d["run"]["scenario"] = "cold"
        with self.assertRaisesRegex(res.Invalid, "unknown scenario"):
            res.validate(d)
        with self.assertRaisesRegex(res.Invalid, "must be positive"):
            res.validate(result(gap=0))
        d = result()
        d["run"]["shaped_mbps"] = -1  # would share the unshaped row's key
        with self.assertRaisesRegex(res.Invalid, "shaped_mbps"):
            res.validate(d)

    def test_unmeasured_bytes_show_a_dash(self):
        d = result()
        d["pods"][0]["bytes_peer"] = None
        self.assertTrue(pod_rows([d])[0].endswith("| 3.0 | – |"))

    def test_duplicate_repetition_is_rejected(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        for name in ("rep1.json", "rep1-retry.json"):
            with open(os.path.join(tmp, name), "w") as fh:
                json.dump(result(), fh)
        with self.assertRaisesRegex(res.Invalid, "same repetition"):
            res.load([tmp])
        # Another arm at the same repetition is a different row: fine.
        with open(os.path.join(tmp, "rep1-retry.json"), "w") as fh:
            json.dump(result("vanilla", "B1", "fine"), fh)
        self.assertEqual(len(res.load([tmp])), 2)

    def test_main_rejects_bad_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        good, bad = result(), copy.deepcopy(result())
        bad["run"]["arm"] = "nope"
        for name, d in (("a.json", good), ("b.json", bad)):
            with open(os.path.join(tmp, name), "w") as fh:
                json.dump(d, fh)
        self.assertEqual(res.main([tmp, "--out", os.path.join(tmp, "t.md")]), 2)
        os.remove(os.path.join(tmp, "b.json"))
        self.assertEqual(res.main([tmp, "--out", os.path.join(tmp, "t.md")]), 0)


class Trace(unittest.TestCase):
    def test_same_seed_same_trace(self):
        self.assertEqual(tr.trace("churn", 1), tr.trace("churn", 1))
        self.assertNotEqual(tr.trace("churn", 1), tr.trace("churn", 2))

    def test_labels_and_order_do_not_depend_on_seed(self):
        for s in ("churn", "sharing", "unrelated"):
            labels = [st["label"] for st in tr.trace(s, 3)]
            self.assertEqual(labels, tr.SCENARIOS[s])
            self.assertEqual(labels, [st["label"] for st in tr.trace(s, 4)])
        at = [st["at"] for st in tr.trace("churn", 3)]
        self.assertEqual(at[0], 0.0)
        self.assertEqual(at, sorted(at))

    def test_burst_is_simultaneous(self):
        steps = tr.trace("burst", 5, replicas=4)
        self.assertEqual([s["at"] for s in steps], [0.0] * 4)
        self.assertEqual(len({s["pod"] for s in steps}), 4)

    def test_unknown_scenario(self):
        with self.assertRaises(ValueError):
            tr.trace("cold", 1)


if __name__ == "__main__":
    unittest.main()
