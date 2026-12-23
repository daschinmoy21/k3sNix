#!/usr/bin/env python3
"""Tests for hack/harness.py that need no cluster.

    python3 -I hack/harness_test.py
"""

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

SPEC = {"name": "t", "runtime": "containerd", "workloads": "ci", "registry": "10.0.0.1:5000",
        "catalog": "/nonexistent", "rtt_ms": 1, "bandwidth_mbps": 1000, "shaped_mbps": None,
        "nodes": [{"name": "w1", "ssh": "x", "cpus": 2, "memory_mib": 1, "worker": True}]}


class Plan(unittest.TestCase):
    def test_every_variant_once_per_repetition_in_seeded_order(self):
        runs = harness.plan(["churn"], 3, seed=7, runtime="containerd")
        want = sorted(harness.variants("containerd"))
        self.assertEqual(len(want), 6)  # B0, B1, B2 coarse and fine, B4, B5
        for rep in (1, 2, 3):
            got = [(a, g) for a, g, _, r in runs if r == rep]
            self.assertEqual(sorted(got), want)
        orders = {tuple((a, g) for a, g, _, r in runs if r == rep) for rep in (1, 2, 3)}
        self.assertGreater(len(orders), 1, "arm order should change between repetitions")
        self.assertEqual(runs, harness.plan(["churn"], 3, seed=7, runtime="containerd"))

    def test_unbuilt_and_containerd_only_arms_are_left_out(self):
        arms = {a for a, _ in harness.variants("docker")}
        self.assertEqual(arms, {"vanilla", "lrscheduler", "default-hoststore", "k3snix"})
        self.assertEqual(harness.variants("docker", ["k3snix"]), [("k3snix", None)])

    def test_the_cluster_kind_decides_the_arms(self):
        self.assertEqual(harness.variants("containerd", kind="p2p"),
                         [("lrscheduler-p2p", "coarse"), ("lrscheduler-p2p", "fine")])
        self.assertEqual(harness.variants("docker", kind="p2p"), [])
        self.assertNotIn("lrscheduler-p2p", {a for a, _ in harness.variants("containerd")})
        self.assertEqual({a for a, _ in harness.variants("containerd", kind="oci")}, {"vanilla", "lrscheduler"})


class Pods(unittest.TestCase):
    def cluster(self):
        c = harness.Cluster(SPEC)
        c._manifests["share-a"] = {"root": "/nix/store/" + "a" * 32 + "-hello"}
        return c

    def test_host_store_pod_fetches_then_runs_from_the_store(self):
        p = json.loads(harness.pod_manifest(self.cluster(), "p", "k3snix", None, "share-a", "r"))
        self.assertEqual(p["spec"]["schedulerName"], "k3snix")
        body = p["spec"]["initContainers"][0]["command"][2]
        self.assertIn('"root": "/nix/store/' + "a" * 32 + '-hello"', body)
        self.assertEqual(p["spec"]["volumes"][0]["hostPath"]["path"], "/nix/store")
        self.assertEqual(p["metadata"]["labels"], {harness.LABEL: "1", f"{harness.LABEL}-run": "r"})

    def test_oci_pod_runs_the_image_from_the_registry(self):
        p = json.loads(harness.pod_manifest(self.cluster(), "p", "lrscheduler", "fine", "share-a", "r"))
        c = p["spec"]["containers"][0]
        self.assertEqual(c["image"], "10.0.0.1:5000/k3snix-oci/share-a:fine")
        self.assertEqual(c["command"], ["/k3snix-sleep"])
        self.assertEqual(p["spec"]["schedulerName"], "lrscheduler")
        self.assertNotIn("initContainers", p["spec"])


def boom(*a, **k):
    raise AssertionError("the cluster was touched")


def labelled(arms, names=None):
    """A kubectl that answers only the node query: nodes w1, w2, ... with
    these k3snix.io/arm labels ("-" for none)."""
    arms = arms.split()
    names = names or [f"w{i + 1}" for i in range(len(arms))]

    def kubectl(args, stdin=None):
        if args[:2] == ["get", "nodes"]:
            return json.dumps({"items": [
                {"metadata": {"name": n, "labels": {} if a == "-" else {"k3snix.io/arm": a}}}
                for n, a in zip(names, arms)]})
        boom()
    return kubectl


TWO = dict(SPEC, nodes=[dict(SPEC["nodes"][0], name="w1"), dict(SPEC["nodes"][0], name="w2")])


class Run(unittest.TestCase):
    def cluster_file(self, spec=SPEC):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "cluster.json")
        with open(path, "w") as fh:
            json.dump(spec, fh)
        return path, tmp

    def campaign(self, *args):
        """main(campaign ...) on a host-store cluster, recording run's arguments."""
        path, tmp = self.cluster_file()
        calls, real_run, real_kind = [], harness.run, harness.Cluster.kind
        harness.run = lambda *a, **k: calls.append(a) or "ok"
        harness.Cluster.kind = lambda self: "hoststore"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = harness.main(["campaign", path, "--seed", "1", "--out", tmp, *args])
        finally:
            harness.run, harness.Cluster.kind = real_run, real_kind
        return rc, calls

    def test_campaign_gives_the_store_state_to_burst_only(self):
        rc, calls = self.campaign("--scenario", "churn", "--scenario", "burst", "--repetitions", "1",
                                  "--store-state", "warm")
        self.assertEqual(rc, 0)
        self.assertEqual({(c[3], c[6]) for c in calls}, {("churn", None), ("burst", "warm")})

    def test_each_repetition_has_its_own_seed_shared_by_its_arms(self):
        rc, calls = self.campaign("--scenario", "churn", "--repetitions", "2")
        self.assertEqual({(c[5], c[4]) for c in calls}, {(1, 1001), (2, 1002)})

    def test_campaign_clears_the_limit_even_when_interrupted(self):
        path, tmp = self.cluster_file(dict(SPEC, shaped_mbps=10))
        calls, real = [], (harness.run, harness.Cluster.kind, harness._ssh)

        def interrupted(*a, **k):
            raise KeyboardInterrupt
        harness.run, harness.Cluster.kind = interrupted, lambda self: "hoststore"
        harness._ssh = lambda n, cmd: calls.append((n["name"], cmd))
        try:
            with self.assertRaises(KeyboardInterrupt):
                harness.main(["campaign", path, "--seed", "1", "--out", tmp, "--scenario", "churn"])
        finally:
            harness.run, harness.Cluster.kind, harness._ssh = real
        self.assertEqual(calls, [("w1", "k3snix-shape off")])

    def test_campaign_with_no_runnable_arm_fails(self):
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
            self.campaign("--scenario", "churn", "--arm", "lrscheduler-p2p")
        self.assertEqual(e.exception.code, 2)

    def test_cluster_file_is_checked_up_front(self):
        spec = {k: v for k, v in SPEC.items() if k != "rtt_ms"}
        spec["nodes"] = [{k: v for k, v in SPEC["nodes"][0].items() if k != "cpus"}]
        with self.assertRaisesRegex(ValueError, r"missing rtt_ms, nodes\[0\]\.cpus"):
            harness.Cluster(spec)
        with self.assertRaisesRegex(ValueError, "must be measured"):
            harness.Cluster(dict(SPEC, rtt_ms=None))
        harness.Cluster(dict(SPEC, name="local", rtt_ms=None, bandwidth_mbps=None))

    def test_bad_store_state_fails_before_touching_the_cluster(self):
        c = harness.Cluster(SPEC, kubectl=boom, node_exec=boom)
        with self.assertRaisesRegex(ValueError, "churn runs from"):
            harness.run(c, "k3snix", None, "churn", 1, store_state="warm")

    def test_the_kind_comes_from_every_node_label(self):
        self.assertEqual(harness.Cluster(TWO, kubectl=labelled("k3snix default-hoststore")).kind(), "hoststore")
        self.assertEqual(harness.Cluster(TWO, kubectl=labelled("vanilla lrscheduler")).kind(), "oci")
        # P2P agents with a plain server: the mirror is off.
        with self.assertRaisesRegex(ValueError, "of one kind"):
            harness.Cluster(TWO, kubectl=labelled("lrscheduler lrscheduler-p2p")).kind()
        # One node unlabelled.
        with self.assertRaisesRegex(ValueError, "of one kind"):
            harness.Cluster(TWO, kubectl=labelled("lrscheduler-p2p -")).kind()

    def test_the_cluster_file_must_name_the_kubernetes_nodes(self):
        # An SSH alias as the name: seeding and the image wait would miss it.
        with self.assertRaisesRegex(ValueError, r"\['w1', 'w2'\] are not the Kubernetes nodes \['lab-w1', 'w2'\]"):
            harness.Cluster(TWO, kubectl=labelled("k3snix k3snix", ["lab-w1", "w2"])).kind()
        with self.assertRaisesRegex(ValueError, "are not the Kubernetes nodes"):
            harness.Cluster(TWO, kubectl=labelled("k3snix")).kind()

    def test_the_watch_is_live_before_reset_and_closed_on_failure(self):
        log = []

        class W:
            def __init__(self, selector):
                log.append("watch")

            def close(self):
                log.append("close")

        def kubectl(args, stdin=None):
            if args[:2] == ["get", "nodes"]:
                return labelled("k3snix")(args)
            log.append(args[0])
            raise RuntimeError("stop")
        c = harness.Cluster(SPEC, kubectl=kubectl, node_exec=boom)
        c.watch = W
        with self.assertRaisesRegex(RuntimeError, "stop"):
            harness.run(c, "k3snix", None, "churn", 1)
        self.assertEqual(log, ["watch", "delete", "close"])  # delete is reset's first step

    def test_an_arm_the_nodes_cannot_run_is_refused_before_reset(self):
        c = harness.Cluster(SPEC, kubectl=labelled("vanilla"), node_exec=boom)
        with self.assertRaisesRegex(ValueError, "k3snix does not run on a oci cluster"):
            harness.run(c, "k3snix", None, "churn", 1)
        c = harness.Cluster(SPEC, kubectl=labelled("k3snix"), node_exec=boom)
        with self.assertRaisesRegex(ValueError, "does not run on a hoststore"):
            harness.run(c, "lrscheduler-p2p", "fine", "churn", 1)


class ScaleBytes(unittest.TestCase):
    def scale(self, args):
        dep = {"spec": {"template": {"spec": {"containers": [{"args": args}]}}}}
        return harness.extender_scale_bytes(harness.Cluster(SPEC, kubectl=lambda a, stdin=None: json.dumps(dep)))

    def test_reads_the_deployed_flag_or_the_default(self):
        self.assertEqual(self.scale(["-listen=:9870", "-scale-bytes=0"]), 0)
        self.assertEqual(self.scale(["--scale-bytes", "1048576"]), 1048576)
        self.assertEqual(self.scale(["-listen=:9870", "-scale-bytes-x=5"]), harness.EXTENDER_DEFAULT_SCALE_BYTES)
        self.assertEqual(self.scale([]), 256 << 20)
        with self.assertRaisesRegex(ValueError, "no value"):
            self.scale(["-listen=:9870", "-scale-bytes"])

    def test_default_matches_the_extender(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "internal", "extender", "extender.go")).read()
        m = re.search(r"DefaultScaleBytes\s*=\s*(\d+) << (\d+)", src)
        self.assertIsNotNone(m, "DefaultScaleBytes not found in extender.go")
        self.assertEqual(harness.EXTENDER_DEFAULT_SCALE_BYTES, int(m[1]) << int(m[2]))


class PinnedSsh(unittest.TestCase):
    def test_ssh_trusts_only_the_given_known_hosts(self):
        calls, real = [], harness.subprocess.run
        harness.subprocess.run = lambda args, **kw: calls.append(args) or types.SimpleNamespace(stdout="")
        try:
            harness._ssh({"ssh": "root@n"}, "true", "/c/known_hosts")
            harness._ssh({"ssh": "root@n"}, "true")
        finally:
            harness.subprocess.run = real
        self.assertIn("UserKnownHostsFile=/c/known_hosts", calls[0])
        self.assertIn("StrictHostKeyChecking=yes", calls[0])
        self.assertEqual(calls[1], ["ssh", "root@n", "true"])


class ExtenderArgs(unittest.TestCase):
    def cluster(self, args):
        dep = {"spec": {"template": {"spec": {"containers": [{"args": args}]}}}}
        return harness.Cluster(SPEC, kubectl=lambda a, stdin=None: json.dumps(dep))

    def test_reads_the_deployed_flag(self):
        c = self.cluster(["-listen=:9870", "-recent-window=30s", "--agent-timeout", "500ms"])
        self.assertEqual(harness.extender_arg(c, "recent-window"), "30s")
        self.assertEqual(harness.extender_arg(c, "agent-timeout"), "500ms")
        self.assertIsNone(harness.extender_arg(c, "recent"))
        self.assertIsNone(harness.extender_arg(self.cluster([]), "recent-window"))
        with self.assertRaisesRegex(ValueError, "no value"):
            harness.extender_arg(self.cluster(["-listen=:9870", "-recent-window"]), "recent-window")

    def test_go_durations(self):
        for s, want in [("0", 0), ("10s", 10), ("500ms", 0.5), ("1m30s", 90), ("1.5h", 5400)]:
            self.assertAlmostEqual(harness.go_duration_s(s), want, msg=s)
        for bad in ["10", "s", "10x", "10s ", ""]:
            with self.assertRaises(ValueError, msg=bad):
                harness.go_duration_s(bad)

    def test_default_matches_the_extender(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "internal", "extender", "extender.go")).read()
        m = re.search(r"DefaultRecentWindow\s*=\s*(\d+) \* time\.Second", src)
        self.assertIsNotNone(m, "DefaultRecentWindow not found in extender.go")
        self.assertEqual(harness.EXTENDER_DEFAULT_RECENT_WINDOW_S, int(m[1]))


class ShapeTest(unittest.TestCase):
    def cluster(self, shaped, shows):
        calls = []

        def node_exec(n, cmd):
            calls.append((n["name"], cmd))
            return shows.pop(0) if cmd.endswith("show") else ""
        c = harness.Cluster(dict(SPEC, shaped_mbps=shaped), kubectl=boom, node_exec=node_exec)
        return c, calls

    def test_every_node_gets_the_limit_and_is_read_back(self):
        c, calls = self.cluster(2.5, ["2.5\n"] * len(SPEC["nodes"]))
        harness.shape(c)
        names = [n["name"] for n in SPEC["nodes"]]
        self.assertEqual(calls, [x for n in names for x in [(n, "k3snix-shape 2.5"), (n, "k3snix-shape show")]])

    def test_unshaped_clears_a_leftover_limit(self):
        c, calls = self.cluster(None, ["off"] * len(SPEC["nodes"]))
        harness.shape(c)
        self.assertEqual(calls[0][1], "k3snix-shape off")

    def test_a_limit_not_in_force_fails_the_run(self):
        c, _ = self.cluster(10, ["off"])
        with self.assertRaisesRegex(RuntimeError, "tc limit is off, want 10"):
            harness.shape(c)
        c, _ = self.cluster(None, ["30"])
        with self.assertRaisesRegex(RuntimeError, "tc limit is 30, want off"):
            harness.shape(c)


def dig(c):
    return "sha256:" + c * 64


class OciBytes(unittest.TestCase):
    """churn-v1 is held by w1 before the run. v1 and v2 share the base layer b."""

    MANIFESTS = {"v1": {"config": {"digest": dig("1"), "size": 5},
                        "layers": [{"digest": dig("b"), "size": 100}, {"digest": dig("c"), "size": 10}]},
                 "v2": {"config": {"digest": dig("2"), "size": 6},
                        "layers": [{"digest": dig("b"), "size": 100}, {"digest": dig("d"), "size": 20}]}}
    HELD = {"w1": {"v1"}, "w2": set()}

    def test_the_registry_log_gives_bytes_per_node_and_blob(self):
        # Lines as registry 3.1.1 writes them, the structured line included.
        def line(ip, method, what, status, n):
            return f'{ip} - - [23/Dec/2026:15:20:10 +0530] "{method} /v2/k3snix-oci/{what} HTTP/1.1" {status} {n} "" "containerd/v2.3.5"\n'
        blob = f"v2/blobs/{dig('d')}"
        log = (line("10.0.0.2", "HEAD", blob, 200, 0) + line("10.0.0.2", "GET", "v2/manifests/fine", 200, 900)
               + f'time="x" level=info msg="response completed" http.request.uri="/v2/k3snix-oci/{blob}" http.response.written=20\n'
               + line("10.0.0.2", "GET", blob, 206, 15) + line("10.0.0.2", "GET", blob, 206, 5)
               + line("10.0.0.2", "GET", blob, 404, 157) + line("10.0.0.9", "GET", blob, 200, 20))
        nodes = {"items": [{"metadata": {"name": n}, "status": {"addresses": [
            {"type": "Hostname", "address": n}, {"type": "InternalIP", "address": ip}]}}
            for n, ip in (("s", "10.0.0.1"), ("w1", "10.0.0.2"))]}
        calls = []

        def node_exec(n, cmd):
            calls.append((n["name"], cmd))
            return "-- cursor: s=ab;i=1\n" if "--show-cursor" in cmd else log
        spec = dict(SPEC, nodes=[dict(SPEC["nodes"][0], name="w1"), dict(SPEC["nodes"][0], name="s", worker=False)])
        r = harness.RegistryLog(harness.Cluster(spec, kubectl=lambda a, stdin=None: json.dumps(nodes), node_exec=node_exec))
        self.assertEqual(r.blobs(), {("w1", "v2", dig("d")): 20, ("10.0.0.9", "v2", dig("d")): 20})
        self.assertEqual({n for n, _ in calls}, {"s"})
        self.assertIn("'--after-cursor=s=ab;i=1'", calls[1][1])

    def test_each_pull_counts_once_and_shared_layers_are_hits(self):
        sent = {("w1", "v2", dig("2")): 6, ("w1", "v2", dig("d")): 20,
                ("w2", "v2", dig("2")): 6, ("w2", "v2", dig("d")): 20, ("w2", "v2", dig("b")): 100}
        placed = [("a", "w1", "v2", True), ("b", "w2", "v2", True), ("c", "w2", "v2", True), ("d", "w1", "v1", True),
                  ("e", "w2", "v2", False)]
        self.assertEqual(harness.oci_transfers(placed, sent, self.MANIFESTS, self.HELD),
                         {"a": (26, 0, 1, 126), "b": (126, 0, 0, 126), "c": (0, 0, 2, 126), "d": (0, 0, 2, 115)})

    def test_what_arrived_but_the_registry_did_not_send_came_from_a_peer(self):
        # The registry sent the config and, before the peer took over, 30 bytes of b.
        sent = {("w2", "v2", dig("2")): 6, ("w2", "v2", dig("b")): 30}
        got = harness.oci_transfers([("a", "w2", "v2", True), ("b", "w2", "v1", True)], sent | {("w2", "v1", dig("1")): 5},
                                    self.MANIFESTS, self.HELD,
                                    {"w2": {dig(c) for c in "12bcd"}})
        self.assertEqual(got, {"a": (36, 90, 0, 126), "b": (5, 10, 1, 115)})

    def test_bytes_that_cannot_be_right_fail_the_run(self):
        # A cold node's pull with nothing in the log.
        with self.assertRaisesRegex(RuntimeError, "log is incomplete"):
            harness.oci_transfers([("a", "w2", "v2", True)], {}, self.MANIFESTS, self.HELD)
        # Layers sent to a node that ran no pod of that image.
        with self.assertRaisesRegex(RuntimeError, "ran no such pod"):
            harness.oci_transfers([("a", "w1", "v1", True)], {("w2", "v2", dig("d")): 20}, self.MANIFESTS, self.HELD)


class ClusterMetrics(unittest.TestCase):
    def test_cpu_counts_like_the_agent(self):
        # internal/agent/load_test.go: idle and iowait are not busy, guest is inside user.
        c = harness.Cluster(SPEC, node_exec=lambda n, cmd: "cpu  100 0 50 700 100 10 20 20 30 0\n")
        self.assertEqual(harness.cpu_times(c), {"w1": (200, 1000)})

    def test_disk_is_the_sum_over_the_workers(self):
        spec = dict(TWO, nodes=TWO["nodes"] + [dict(SPEC["nodes"][0], name="s", worker=False)])
        c = harness.Cluster(spec, node_exec=lambda n, cmd: '{"store":5,"images":7}')
        self.assertEqual(harness.disk_use(c), (10, 14))


class FakeCluster:
    """Pods are scheduled on the first poll after submission and Ready on
    the second; the clock moves 1 s per poll."""

    watch = None

    def __init__(self, never_ready=()):
        self.now, self.pods, self.never_ready = 0.0, {}, set(never_ready)
        self.applies = []
        self.spec = SPEC
        self._manifests = {"share-a": {"root": "/r"}, "share-b": {"root": "/r"}}

    def root(self, label):
        return self._manifests[label]["root"]

    def kubectl(self, args, stdin=None):
        if args[0] == "apply":
            names = [p["metadata"]["name"] for p in json.loads(stdin)["items"]]
            self.applies.append(names)
            self.pods.update(dict.fromkeys(names, 0))
            return ""
        items = []
        for name, polls in self.pods.items():
            self.pods[name] = polls + 1
            ready = polls >= 1 and name not in self.never_ready
            items.append({"metadata": {"name": name}, "spec": {"nodeName": "w1" if polls >= 0 else None},
                          "status": {"conditions": [{"type": "Ready", "status": str(ready)}]}})
        return json.dumps({"items": items})

    def clock(self):
        return self.now

    def sleep(self, s):
        self.now += 1


class RunPods(unittest.TestCase):
    def test_submits_on_time_and_times_from_submission(self):
        f = FakeCluster()
        steps = [{"at": 0.0, "pod": "a", "label": "share-a"}, {"at": 3.0, "pod": "b", "label": "share-b"}]
        got = harness.run_pods(f, "vanilla", "fine", steps, "r", timeout=10, clock=f.clock, sleep=f.sleep)
        self.assertEqual(got, {"a": ("w1", 0.0, 1.0), "b": ("w1", 0.0, 1.0)})
        self.assertEqual(f.now, 4.0)  # b went in at 3 s and was Ready a poll later

    def test_a_pod_never_ready_times_out_as_null(self):
        f = FakeCluster(never_ready={"b"})
        steps = [{"at": 0.0, "pod": "a", "label": "share-a"}, {"at": 0.0, "pod": "b", "label": "share-a"}]
        got = harness.run_pods(f, "vanilla", "fine", steps, "r", timeout=5, clock=f.clock, sleep=f.sleep)
        self.assertEqual(got["a"][2], 1.0)
        self.assertIsNone(got["b"][2])
        self.assertLessEqual(f.now, 7)

    def test_pods_due_together_go_in_one_request(self):
        f = FakeCluster()
        steps = [{"at": 0.0, "pod": f"r{i}", "label": "share-a"} for i in range(6)]
        harness.run_pods(f, "vanilla", "fine", steps, "r", timeout=5, clock=f.clock, sleep=f.sleep)
        self.assertEqual(f.applies, [[f"r{i}" for i in range(6)]])


class ImageStatus(unittest.TestCase):
    """status.images as the kubelet reports it: last run's image until the
    sync, then the seeded one, with digests and unrelated images around."""

    def cluster(self, syncs_after):
        reg = SPEC["registry"]
        old = {"names": [f"{reg}/k3snix-oci/churn-v1:fine", f"{reg}/k3snix-oci/churn-v1@sha256:aa"]}
        new = {"names": [f"{reg}/k3snix-oci/share-a:fine", f"{reg}/k3snix-oci/share-a@sha256:bb"]}
        other = {"names": ["docker.io/rancher/mirrored-pause:3.10"]}
        calls = []

        def kubectl(args, stdin=None):
            calls.append(args)
            imgs = [other, new if len(calls) > syncs_after else old]
            return json.dumps({"items": [{"metadata": {"name": "w1"}, "status": {"images": imgs}},
                                         {"metadata": {"name": "w2"}, "status": {"images": [other]}}]})
        return harness.Cluster(SPEC, kubectl=kubectl), calls

    def want(self):
        return {"w1": [f"{SPEC['registry']}/k3snix-oci/share-a:fine"], "w2": []}

    def test_waits_until_every_node_reports_its_store(self):
        c, calls = self.cluster(syncs_after=3)
        now = [0.0]
        harness.wait_image_status(c, self.want(), timeout=60, clock=lambda: now[0],
                                  sleep=lambda s: now.__setitem__(0, now[0] + s))
        self.assertEqual(len(calls), 4)

    def test_a_status_that_never_catches_up_fails_the_run(self):
        c, _ = self.cluster(syncs_after=1000)
        now = [0.0]
        with self.assertRaisesRegex(RuntimeError, "still differs from the stores after 10 s"):
            harness.wait_image_status(c, self.want(), timeout=10, clock=lambda: now[0],
                                      sleep=lambda s: now.__setitem__(0, now[0] + s))


class Watch(unittest.TestCase):
    def test_each_object_is_stamped_when_its_last_line_arrives(self):
        w = harness._Watch.__new__(harness._Watch)
        pod = json.dumps({"metadata": {"name": "a"}}, indent=4).splitlines(keepends=True)
        w.proc = type("P", (), {"stdout": iter(pod + pod)})()
        w.events = harness.queue.Queue()
        w._read()
        got = w()
        self.assertEqual([p["metadata"]["name"] for _, p in got], ["a", "a"])
        self.assertLessEqual(got[0][0], got[1][0])

    def test_a_watch_that_ended_is_an_error_not_a_slow_pod(self):
        w = harness._Watch.__new__(harness._Watch)
        w.events = harness.queue.Queue()
        w.proc = type("P", (), {"poll": lambda self: 1, "returncode": 1})()
        with self.assertRaisesRegex(RuntimeError, "watch ended with status 1"):
            w()


if __name__ == "__main__":
    unittest.main()
