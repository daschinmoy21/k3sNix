#!/usr/bin/env python3
"""Run benchmark scenarios on a cluster and write one result file per run.

    hack/harness.py run CLUSTER.json --arm ARM [--granularity G]
        --scenario S --seed N [--repetition R] [--store-state cold|warm]
        [--gap S] [--replicas N] --out DIR
    hack/harness.py campaign CLUSTER.json --scenario S [--scenario S ...]
        --seed N [--repetitions N] [--arm ARM ...] [--store-state cold|warm]
        [--gap S] [--replicas N] --out DIR

One run is one arm (and granularity) on one scenario (spec.md 6.4):
  1. reset: delete the harness's pods, `k3snix-store-state reset` on every
     node, and restart the agents on a host-store cluster (#60);
  2. set up the store state: skew deploys the seed label as a real pod
     through the arm and deletes it; sharing, unrelated and a warm burst
     seed it on one worker, chosen by the seed so every arm gets the same;
  3. snapshot every node's store into DIR/snapshots/RUN/; for the OCI arms,
     wait until every node's status.images lists exactly the images its
     snapshot holds, since ImageLocality and LRScheduler read them there and
     the kubelet refreshes them only every ~30 s;
  4. replay hack/trace.py's trace and wait until every pod is Ready: pods
     due together (a burst) go in one request, each is timed from just
     before it, and changes are stamped as a `kubectl get -w` stream
     delivers them;
  5. write DIR/RUN.json in the k3snix-result/1 schema (hack/results.py).

campaign runs every arm the cluster supports, or the --arm ones, for each
scenario and repetition, in an order shuffled per repetition. Repetition R
uses seed N*1000+R for its trace and seeded worker, the same for every arm.
--store-state applies to burst only.

Which arms a cluster supports comes from its nodes' k3snix.io/arm labels
(nix/node.nix), which must all be of one kind: host-store nodes run every
arm but B3; vanilla or lrscheduler nodes run the OCI arms B0 to B2; and
lrscheduler-p2p nodes, whose embedded registry mirror is cluster-wide, run
B3 alone.

CLUSTER.json, for a cluster that already runs the k3snix components and
LRScheduler (deploy/):
  {"name", "runtime" (containerd|docker), "workloads" (bench|ci),
   "registry" (host:port), "catalog" (directory of <label>.json manifests),
   "rtt_ms", "bandwidth_mbps" (measured; null only for the "local" test
   cluster), "shaped_mbps" (the tc limit every node's private interface
   gets before each run, k3snix-shape; null: unshaped, and any limit left
   from an earlier run is removed),
   "nodes": [{"name" (the Kubernetes node name), "ssh" (user@host), "cpus", "memory_mib",
              "worker" (true: runs workload pods)}]}
kubectl uses the usual KUBECONFIG. A host-store pod's bytes come from its
fetch reply, an OCI pod's from the registry's access log (oci_transfers).
docs/evaluation.md, Metrics, defines the cluster metrics. Standard library
only; run it with python3 -I.
"""

import argparse
import json
import os
import queue
import random
import re
import shlex
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import results  # noqa: E402

tr = results._trace
HOST_STORE = {"k3snix", "default-hoststore"}
P2P = "lrscheduler-p2p"
SCHEDULER = {"k3snix": "k3snix", "default-hoststore": "default-scheduler",
             "vanilla": "default-scheduler", "lrscheduler": "lrscheduler", P2P: "lrscheduler"}
# What each kind of node runs: host-store nodes have the agent and the
# registry; OCI nodes only the registry; P2P nodes the cluster-wide mirror.
ARMS_ON = {"hoststore": set(SCHEDULER) - {P2P}, "oci": {"vanilla", "lrscheduler"}, "p2p": {P2P}}
LABEL = "k3snix.io/bench"
POLL_S = 0.25
# internal/extender DefaultRecentWindow: the extender's -recent-window when
# its deployment does not set it.
EXTENDER_DEFAULT_RECENT_WINDOW_S = 10
IMAGE_SYNC_S = 120  # the kubelet lists images every ~30 s and writes them within ~10 s


class Cluster:
    """The cluster and how to reach it. kubectl(args, stdin=None) and
    node_exec(node, command) return stdout and raise on failure."""

    KEYS = {"name", "runtime", "workloads", "registry", "catalog", "rtt_ms", "bandwidth_mbps",
            "shaped_mbps", "nodes"}
    NODE_KEYS = {"name", "ssh", "cpus", "memory_mib", "worker"}

    def __init__(self, spec, kubectl=None, node_exec=None):
        # Checked now, not when the result is written after a whole run.
        missing = sorted(self.KEYS - spec.keys())
        missing += [f"nodes[{i}].{k}" for i, n in enumerate(spec.get("nodes", []))
                    for k in sorted(self.NODE_KEYS - n.keys())]
        if missing:
            raise ValueError(f"cluster file: missing {', '.join(missing)} (use null for unmeasured values)")
        if spec["name"] != results.LOCAL and (spec["rtt_ms"] is None or spec["bandwidth_mbps"] is None):
            raise ValueError("cluster file: rtt_ms and bandwidth_mbps must be measured (spec.md 6.5)")
        self.spec = spec
        # A watch needs a real kubectl; adapters (the VM test) are polled.
        self.watch = _Watch if kubectl is None else None
        self.kubectl = kubectl or _kubectl
        self.node_exec = node_exec or _ssh
        self.workers = sorted(n["name"] for n in spec["nodes"] if n.get("worker"))
        self._manifests = {}

    def manifest(self, label):
        if label not in self._manifests:
            with open(os.path.join(self.spec["catalog"], f"{label}.json")) as fh:
                self._manifests[label] = json.load(fh)
        return self._manifests[label]

    def root(self, label):
        return self.manifest(label)["root"]

    def store_state(self, node, *args):
        return self.node_exec(node, shlex.join(["k3snix-store-state", *args]))

    def kind(self):
        """hoststore, oci or p2p, from every node's k3snix.io/arm label.
        Also checks that the cluster file names exactly the Kubernetes
        nodes, which seeding and the image-status wait rely on."""
        nodes = json.loads(self.kubectl(["get", "nodes", "-o", "json"]))["items"]
        names = sorted(n["metadata"]["name"] for n in nodes)
        if names != sorted(n["name"] for n in self.spec["nodes"]):
            raise ValueError(f"cluster file nodes {sorted(n['name'] for n in self.spec['nodes'])} "
                             f"are not the Kubernetes nodes {names}")
        arms = {n["metadata"]["name"]: n["metadata"].get("labels", {}).get("k3snix.io/arm") for n in nodes}
        kinds = {None if a is None else "p2p" if a == P2P else "hoststore" if a in HOST_STORE else "oci"
                 for a in arms.values()}
        if len(kinds) != 1 or None in kinds:
            raise ValueError(f"every node needs a k3snix.io/arm label of one kind; got {arms}")
        return kinds.pop()


class _Watch:
    """`kubectl get pods -w` in a thread; each change stamped as it arrives."""

    def __init__(self, selector):
        self.proc = subprocess.Popen(["kubectl", "get", "pods", "-l", selector, "-w", "-o", "json"],
                                     stdout=subprocess.PIPE, text=True)
        self.events = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        buf = []
        for line in self.proc.stdout:
            buf.append(line)
            if line.rstrip() == "}":  # kubectl ends each object at column 0
                self.events.put((time.monotonic(), json.loads("".join(buf))))
                buf = []

    def __call__(self):
        out = []
        while not self.events.empty():
            out.append(self.events.get())
        if not out and self.proc.poll() is not None:
            raise RuntimeError(f"kubectl watch ended with status {self.proc.returncode}")
        return out

    def close(self):
        self.proc.kill()
        self.proc.wait()


def _kubectl(args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True,
                          check=True).stdout


def _ssh(node, command, known_hosts=None):
    opts = known_hosts and ["-o", f"UserKnownHostsFile={known_hosts}", "-o", "StrictHostKeyChecking=yes",
                            "-o", "BatchMode=yes"]
    return subprocess.run(["ssh", *(opts or []), node["ssh"], command], capture_output=True, text=True,
                          check=True).stdout


def variants(runtime, arms=None, kind="hoststore"):
    """Every (arm, granularity) to run: the arms of results.ARMS that run on
    runtime and on this kind of cluster, or the given ones."""
    out = []
    for arm, grans in results.ARMS.items():
        if arms and arm not in arms:
            continue
        if arm not in ARMS_ON[kind] or (arm in results.CONTAINERD_ONLY and runtime != "containerd"):
            continue
        out += [(arm, g) for g in grans]
    return out


def plan(scenarios, repetitions, seed, runtime, arms=None, kind="hoststore"):
    """The campaign's runs in order: per repetition and scenario, every
    variant once, shuffled with a generator seeded by seed and repetition."""
    runs = []
    for rep in range(1, repetitions + 1):
        for scenario in scenarios:
            order = variants(runtime, arms, kind)
            random.Random(f"{seed}:{rep}:{scenario}").shuffle(order)
            runs += [(arm, g, scenario, rep) for arm, g in order]
    return runs


def pod_manifest(cluster, name, arm, granularity, label, run_id):
    meta = {"name": name, "labels": {LABEL: "1", f"{LABEL}-run": run_id}}
    spec = {"schedulerName": SCHEDULER[arm], "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 0}
    if arm in HOST_STORE:
        # deploy/examples/hello-hoststore.yaml: the agent fetches the closure
        # in an init container, and the app runs from the host store.
        root = cluster.root(label)
        meta["annotations"] = {"k3snix.io/root": root}
        env = [{"name": "HOST_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}},
               {"name": "POD_UID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}}]
        spec["initContainers"] = [{
            "name": "k3snix-fetch", "image": "k3snix:nix", "imagePullPolicy": "Never", "env": env,
            "command": ["/bin/k3snix-agent", "-probe-url=http://$(HOST_IP):9860/v1/fetch",
                        "-probe-body=" + json.dumps({"root": root, "pod_uid": "$(POD_UID)"})]}]
        spec["containers"] = [{
            "name": "app", "image": "k3snix:nix", "imagePullPolicy": "Never",
            "command": ["sleep", "infinity"],
            "volumeMounts": [{"name": "nix-store", "mountPath": "/nix/store", "readOnly": True}]}]
        spec["volumes"] = [{"name": "nix-store",
                            "hostPath": {"path": "/nix/store", "type": "Directory"}}]
    else:
        image = f"{cluster.spec['registry']}/k3snix-oci/{label}:{granularity}"
        # /k3snix-sleep is in every image's shared layer (nix/images.nix).
        spec["containers"] = [{"name": "app", "image": image, "imagePullPolicy": "IfNotPresent",
                               "command": ["/k3snix-sleep"]}]
    return json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": spec})


def _ready(pod):
    return any(c["type"] == "Ready" and c["status"] == "True"
               for c in pod.get("status", {}).get("conditions", []))


def run_pods(cluster, arm, granularity, steps, run_id, timeout, watch=None, clock=time.monotonic,
             sleep=time.sleep):
    """Submit steps at their times and follow them until every pod is Ready
    or the timeout after the last submission passes, through watch if given
    (already live, so its start-up delays no pod) or by polling. Returns
    {pod: (node, scheduling_s, ready_s)} measured from just before each
    pod's request."""
    selector = f"{LABEL}-run={run_id}"
    start = clock()
    submitted, seen = {}, {}
    pending = sorted(steps, key=lambda s: s["at"])
    deadline = None
    while True:
        due = []
        while pending and pending[0]["at"] <= clock() - start:
            due.append(pending.pop(0))
        if due:
            # One request for all that are due, so a burst reaches the
            # scheduler together rather than one placed pod at a time.
            items = [json.loads(pod_manifest(cluster, s["pod"], arm, granularity, s["label"], run_id))
                     for s in due]
            t = clock()
            cluster.kubectl(["apply", "-f", "-"],
                            json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
            for s in due:
                submitted[s["pod"]] = t
                seen[s["pod"]] = [None, None, None]
        if not pending and deadline is None:
            deadline = clock() + timeout
        if watch:
            events = watch()
        else:
            # Polled: stamp with the middle of the request.
            t0 = clock()
            items = json.loads(cluster.kubectl(["get", "pods", "-l", selector, "-o", "json"]))["items"]
            t = (t0 + clock()) / 2
            events = [(t, p) for p in items]
        for t, p in events:
            name = p["metadata"]["name"]
            if name not in seen:
                continue
            node = p["spec"].get("nodeName")
            if node and seen[name][0] is None:
                seen[name][0], seen[name][1] = node, round(max(t - submitted[name], 0), 3)
            if _ready(p) and seen[name][2] is None:
                seen[name][2] = round(max(t - submitted[name], 0), 3)
        if not pending and all(v[2] is not None for v in seen.values()):
            break
        if deadline is not None and clock() > deadline:
            break
        sleep(0.02 if watch else POLL_S)
    return {k: tuple(v) for k, v in seen.items()}


def wait_image_status(cluster, want, timeout=IMAGE_SYNC_S, clock=time.monotonic, sleep=time.sleep):
    """Wait until each node's status.images lists exactly the benchmark
    images in want ({node: sorted tags}), so an OCI scheduler sees this run's
    stores rather than the last run's."""
    prefix = f"{cluster.spec['registry']}/k3snix-oci/"
    end = clock() + timeout
    while True:
        nodes = json.loads(cluster.kubectl(["get", "nodes", "-o", "json"]))["items"]
        got = {n["metadata"]["name"]: sorted({r for i in n["status"].get("images", []) for r in i["names"]
                                              if r.startswith(prefix) and "@" not in r})
               for n in nodes}
        stale = {k: {"status": got.get(k), "store": v} for k, v in want.items() if got.get(k) != v}
        if not stale:
            return
        if clock() > end:
            raise RuntimeError(f"node image status still differs from the stores after {timeout} s: {stale}")
        sleep(2)


def wait_ready(cluster, name, timeout=600):
    cluster.kubectl(["wait", "--for=condition=Ready", f"pod/{name}", f"--timeout={timeout}s"])


def reset(cluster, kind):
    cluster.kubectl(["delete", "pods", "-l", f"{LABEL}=1", "--wait=true", "--ignore-not-found"])
    for n in cluster.spec["nodes"]:
        cluster.store_state(n, "reset")
    if kind != "hoststore":
        return
    # A restarted agent forgets the paths it held, and its NAR cache.
    cluster.kubectl(["-n", "k3snix", "rollout", "restart", "ds/k3snix-agent"])
    cluster.kubectl(["-n", "k3snix", "rollout", "status", "ds/k3snix-agent", "--timeout=300s"])
    # The extender scores a node it ranked top for a closure as cold for
    # -recent-window; outwait it, so no mark from the last run damps this one.
    window = extender_arg(cluster, "recent-window")
    time.sleep(EXTENDER_DEFAULT_RECENT_WINDOW_S if window is None else go_duration_s(window))


def extender_arg(cluster, flag):
    """The value the deployed k3snix extender gets for -flag, or None when
    its deployment leaves the flag at its default."""
    dep = json.loads(cluster.kubectl(["-n", "k3snix", "get", "deploy", "k3snix-extender", "-o", "json"]))
    args = dep["spec"]["template"]["spec"]["containers"][0].get("args", [])
    for i, a in enumerate(args):
        name, eq, value = a.lstrip("-").partition("=")
        if a.startswith("-") and name == flag:
            if not eq and i + 1 == len(args):
                raise ValueError(f"k3snix-extender: -{flag} is the last argument and has no value")
            return value if eq else args[i + 1]
    return None


GO_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


def go_duration_s(s):
    """Seconds in a Go flag.Duration value such as 10s, 1m30s or 0."""
    if s == "0":
        return 0.0
    parts = re.findall(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)", s)
    if not parts or "".join(n + u for n, u in parts) != s:
        raise ValueError(f"not a Go duration: {s!r}")
    return sum(float(n) * GO_UNITS[u] for n, u in parts)


def shape(cluster):
    """Set every node's tc limit to the cluster file's shaped_mbps, or clear
    it, and read it back, so the result records the limit in force."""
    want = cluster.spec["shaped_mbps"]
    arg = "off" if want is None else str(want)
    for n in cluster.spec["nodes"]:
        cluster.node_exec(n, shlex.join(["k3snix-shape", arg]))
        got = cluster.node_exec(n, "k3snix-shape show").strip()
        ok = got == "off" if want is None else got != "off" and abs(float(got) - want) <= 1e-3 * want
        if not ok:
            raise RuntimeError(f"{n['name']}: tc limit is {got}, want {arg}")


def unshape(cluster):
    """Clear every node's tc limit; returns how many nodes it failed on."""
    failed = 0
    for n in cluster.spec["nodes"]:
        try:
            cluster.node_exec(n, "k3snix-shape off")
        except Exception as e:  # one unreachable node must not leave the rest shaped
            failed += 1
            print(f"FAILED to clear the tc limit on {n['name']}: {e}", file=sys.stderr, flush=True)
    return failed


def seed_state(cluster, arm, granularity, scenario, state, seed, run_id):
    """Put the cluster in the scenario's starting state; returns the seeded
    worker, or None."""
    w = tr.WORKLOADS[cluster.spec["workloads"]]
    if state == "cold":
        return None
    label = w["burst"] if scenario == "burst" else w["seed"][scenario]
    if state == "skew":
        # A real deploy through the arm under test.
        name = f"seed-{run_id}"
        cluster.kubectl(["apply", "-f", "-"],
                        pod_manifest(cluster, name, arm, granularity, label, run_id + "-seed"))
        wait_ready(cluster, name)
        node = json.loads(cluster.kubectl(["get", "pod", name, "-o", "json"]))["spec"]["nodeName"]
        cluster.kubectl(["delete", "pod", name, "--wait=true"])
        return node
    node = random.Random(seed).choice(cluster.workers)
    target = next(n for n in cluster.spec["nodes"] if n["name"] == node)
    if arm in HOST_STORE:
        cluster.store_state(target, "seed-closure", cluster.root(label))
    else:
        cluster.store_state(target, "seed-image", label, granularity)
    return node


def fetch_reply(cluster, pod):
    try:
        return json.loads(cluster.kubectl(["logs", pod, "-c", "k3snix-fetch"]))
    except Exception:
        return None


# The registry's access log, one line per request (combined log format): the
# client, the image label, the blob and the bytes sent.
BLOB_GET = re.compile(r'^(\S+) \S+ \S+ \[[^\]]*\] "GET /v2/k3snix-oci/([^/ ]+)/blobs/(sha256:[0-9a-f]{64}) '
                      r'[^"]*" 20[06] (\d+)', re.M)
MANIFEST_TYPES = ("application/vnd.docker.distribution.manifest.v2+json, "
                  "application/vnd.oci.image.manifest.v1+json")


class RegistryLog:
    """What the registry sends to each node from now on."""

    def __init__(self, cluster):
        self.cluster = cluster
        items = json.loads(cluster.kubectl(["get", "nodes", "-o", "json"]))["items"]
        self.node_of = {a["address"]: n["metadata"]["name"] for n in items
                        for a in n["status"]["addresses"] if a["type"] == "InternalIP"}
        host = cluster.spec["registry"].rpartition(":")[0]
        if host not in self.node_of:
            raise ValueError(f"no node has the registry's address {host}: {self.node_of}")
        self.server = next(n for n in cluster.spec["nodes"] if n["name"] == self.node_of[host])
        out = cluster.node_exec(self.server, "journalctl -u docker-registry -n 0 --show-cursor")
        self.cursor = out.rpartition("-- cursor: ")[2].strip()
        if not self.cursor:
            raise RuntimeError(f"journalctl gave no cursor: {out!r}")

    def blobs(self):
        """{(node, label, digest): bytes sent} since the start."""
        log = self.cluster.node_exec(self.server, "journalctl --sync && journalctl -u docker-registry -o cat "
                                     + shlex.quote(f"--after-cursor={self.cursor}"))
        sent = {}
        for ip, label, digest, n in BLOB_GET.findall(log):
            key = (self.node_of.get(ip, ip), label, digest)
            sent[key] = sent.get(key, 0) + int(n)
        return sent

    def manifest(self, label, granularity):
        url = f"http://{self.cluster.spec['registry']}/v2/k3snix-oci/{label}/manifests/{granularity}"
        return json.loads(self.cluster.node_exec(
            self.server, shlex.join(["curl", "-sSf", "-H", f"Accept: {MANIFEST_TYPES}", url])))


def oci_transfers(placed, sent, manifests, held, arrived=None):
    """What each ready pod's image pull moved: {pod: (origin, peer, layers
    already on the node, image bytes)}.

    placed is [(pod, node, label, ready)] in trace order, sent the
    registry's blob bytes (RegistryLog.blobs), held {node: labels it held
    before the run}, and arrived, on a P2P cluster, {node: digests its
    containerd gained}: a blob that arrived but that the registry did not
    send came from a peer. Pods of one image on one node share one pull,
    which counts for the first of them."""
    stray = {k[:2] for k in sent} - {(node, label) for _, node, label, _ in placed}
    if stray:
        raise RuntimeError(f"the registry sent layers to nodes that ran no such pod: {sorted(stray)}")
    out, pulled, claimed = {}, set(), set()
    for pod, node, label, ready in placed:
        if not ready:
            continue
        m = manifests[label]
        config, layers = m["config"]["digest"], {b["digest"]: b["size"] for b in m["layers"]}
        blobs = {config: m["config"]["size"], **layers}
        first = (node, label) not in pulled
        pulled.add((node, label))
        origin = {d: sent[node, label, d] for d in blobs if first and (node, label, d) in sent}
        peer = {}
        for d, size in blobs.items():
            if arrived is not None and d in arrived[node] and (node, d) not in claimed:
                claimed.add((node, d))
                rest = size - sum(n for (at, _, digest), n in sent.items() if (at, digest) == (node, d))
                if rest > 0:
                    peer[d] = rest
        # Every pull of an image the node lacked moves at least its config.
        if first and label not in held[node] and config not in origin and config not in peer:
            raise RuntimeError(f"{pod}: no transfer of {label} to {node} was recorded; the registry log is incomplete")
        out[pod] = (sum(origin.values()), sum(peer.values()),
                    sum(d not in origin and d not in peer for d in layers), sum(blobs.values()))
    return out


def cpu_times(cluster):
    """{worker: (busy, total) jiffies}, counted as internal/agent/load.go does."""
    out = {}
    for n in cluster.spec["nodes"]:
        if n["worker"]:
            # user nice system idle iowait irq softirq steal
            v = [int(x) for x in cluster.node_exec(n, "head -n1 /proc/stat").split()[1:9]]
            out[n["name"]] = (sum(v) - v[3] - v[4], sum(v))
    return out


def disk_use(cluster):
    """(store paths, image store) disk bytes, summed over the workers."""
    got = [json.loads(cluster.store_state(n, "disk")) for n in cluster.spec["nodes"] if n["worker"]]
    return sum(d["store"] for d in got), sum(d["images"] for d in got)


def layers(cluster):
    """{worker: digests in its containerd}."""
    return {n["name"]: {line.split()[0] for line in cluster.store_state(n, "layers").splitlines()}
            for n in cluster.spec["nodes"] if n["worker"]}


def run(cluster, arm, granularity, scenario, seed, repetition=1, store_state=None,
        gap=10.0, replicas=6, out=".", timeout=600, commit=None):
    if arm not in SCHEDULER:
        raise ValueError(f"{arm} is not runnable yet")
    spec = cluster.spec
    w = spec["workloads"]
    states = sorted(results.STATES[scenario])
    state = store_state or (states[0] if len(states) == 1 else "cold")
    if state not in results.STATES[scenario]:
        raise ValueError(f"{scenario} runs from {states}, not {state!r}")
    b = results.ARMS[arm].get(granularity)
    if b is None:
        raise ValueError(f"{granularity!r} is not a granularity of {arm}")
    run_id = f"{scenario}-{b.lower()}-{arm}-{granularity or 'none'}-r{repetition}-s{seed}"
    steps = tr.trace(scenario, seed, gap, replicas, w)
    # Last of the checks: the only one that asks the cluster.
    kind = cluster.kind()
    if arm not in ARMS_ON[kind]:
        raise ValueError(f"{arm} does not run on a {kind} cluster (k3snix.io/arm labels)")

    # Started now, so it is live well before the first pod.
    watch = cluster.watch(f"{LABEL}-run={run_id}") if cluster.watch else None
    registry = before = None
    try:
        reset(cluster, kind)
        disk0 = disk_use(cluster)
        seed_state(cluster, arm, granularity, scenario, state, seed, run_id)
        # After seeding, which need not crawl at the sweep's rates.
        shape(cluster)
        snaps = os.path.join(out, "snapshots", run_id)
        os.makedirs(snaps, exist_ok=True)
        want = {}
        for n in cluster.spec["nodes"]:
            snap = cluster.store_state(n, "snapshot")
            with open(os.path.join(snaps, f"{n['name']}.json"), "w") as fh:
                fh.write(snap)
            want[n["name"]] = sorted(json.loads(snap)["images"])
        if arm not in HOST_STORE:
            wait_image_status(cluster, want)
            registry = RegistryLog(cluster)
            before = layers(cluster) if arm == P2P else None
        cpu0 = cpu_times(cluster)
        measured = run_pods(cluster, arm, granularity, steps, run_id, timeout, watch)
        cpu1 = cpu_times(cluster)
    finally:
        if watch:
            watch.close()

    disk1 = disk_use(cluster)
    moved = {}
    if registry:
        sent = registry.blobs()
        arrived = {n: got - before[n] for n, got in layers(cluster).items()} if arm == P2P else None
        prefix = f"{spec['registry']}/k3snix-oci/"
        held = {n: {r[len(prefix):].rpartition(":")[0] for r in refs} for n, refs in want.items()}
        placed = [(s["pod"], measured[s["pod"]][0], s["label"], measured[s["pod"]][2] is not None) for s in steps]
        moved = oci_transfers(placed, sent, {s["label"]: registry.manifest(s["label"], granularity) for s in steps},
                              held, arrived)

    pods, predicted, needed, reused = [], [], [], []
    for s in steps:
        node, sched, ready = measured.get(s["pod"], (None, None, None))
        p = {"name": s["pod"], "label": s["label"], "node": node, "ready_s": ready,
             "scheduling_s": sched, "download_s": None, "bytes_origin": None, "bytes_peer": None,
             "nar_bytes_origin": None, "nar_bytes_peer": None, "local_hits": None}
        r = fetch_reply(cluster, s["pod"]) if arm in HOST_STORE and ready is not None else None
        if r:
            p.update(download_s=round(r["duration_ms"] / 1000, 3),
                     bytes_origin=r["origin_wire_bytes"], bytes_peer=r["peer_wire_bytes"],
                     nar_bytes_origin=r["origin_bytes"], nar_bytes_peer=r["peer_bytes"],
                     local_hits=r["local_hits"])
            predicted.append(r["predicted_bytes"])
            needed.append(sum(x["narSize"] for x in cluster.manifest(s["label"])["paths"]))
            reused.append(needed[-1] - r["origin_bytes"] - r["peer_bytes"])
        elif s["pod"] in moved:
            origin, peer, hits, size = moved[s["pod"]]
            p.update(bytes_origin=origin, bytes_peer=peer, local_hits=hits)
            needed.append(size)
            reused.append(size - origin - peer)
        pods.append(p)
    util = [(cpu1[n][0] - b) / (cpu1[n][1] - t) for n, (b, t) in cpu0.items()]
    whole = len(needed) == len(pods)  # else a pod's bytes are unknown, and so are the sums
    metrics = {
        "predicted_bytes": sum(predicted) if whole and predicted else None,
        "fetched_bytes": sum(p["nar_bytes_origin"] + p["nar_bytes_peer"] for p in pods) if whole and predicted else None,
        "cache_hit_ratio": round(sum(reused) / sum(needed), 4) if whole else None,
        "warmest_cpu": round(max(util), 4), "balance_std": round(statistics.pstdev(util), 4),
        "store_bytes": disk1[0] - disk0[0], "image_store_bytes": disk1[1] - disk0[1],
    }
    gapped = scenario != "burst" and len(tr.WORKLOADS[w]["trace"][scenario]) > 1
    doc = {
        "schema": results.SCHEMA,
        "run": {
            "cluster": spec["name"],
            "nodes": [{k: n[k] for k in ("name", "cpus", "memory_mib")} for n in spec["nodes"]],
            "rtt_ms": spec["rtt_ms"], "bandwidth_mbps": spec["bandwidth_mbps"],
            "runtime": spec["runtime"], "arm": arm, "b": b, "granularity": granularity,
            "workloads": w, "scenario": scenario, "store_state": state,
            "shaped_mbps": spec["shaped_mbps"], "gap_s": gap if gapped else None,
            "replicas": replicas if scenario == "burst" else None,
            "scale_bytes": extender_scale_bytes(cluster) if arm == "k3snix" else None,
            "repetition": repetition, "seed": seed, "commit": commit or _commit(),
        },
        "pods": pods,
        "cluster": metrics,
    }
    results.validate(doc)
    path = os.path.join(out, f"{run_id}.json")
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=1)
    return path


# internal/extender DefaultScaleBytes: what the extender scores with when
# its deployment does not pass -scale-bytes.
EXTENDER_DEFAULT_SCALE_BYTES = 256 << 20


def extender_scale_bytes(cluster):
    """The -scale-bytes of the deployed k3snix extender (#101): 0 is
    held-share scoring, the rule of the offline model and the VM test."""
    value = extender_arg(cluster, "scale-bytes")
    return EXTENDER_DEFAULT_SCALE_BYTES if value is None else int(value)


def _commit():
    try:
        return subprocess.run(["git", "-C", HERE, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return "unknown"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "campaign"):
        s = sub.add_parser(name)
        s.add_argument("cluster")
        s.add_argument("--seed", type=int, required=True)
        s.add_argument("--gap", type=float, default=10.0)
        s.add_argument("--replicas", type=int, default=6)
        s.add_argument("--timeout", type=float, default=600, help="seconds after the last pod")
        s.add_argument("--out", required=True)
        s.add_argument("--store-state", choices=["cold", "warm"], help="burst only; default cold")
    r = sub.choices["run"]
    r.add_argument("--arm", required=True, choices=list(SCHEDULER))
    r.add_argument("--granularity", choices=["coarse", "fine"])
    r.add_argument("--scenario", required=True, choices=list(results.STATES))
    r.add_argument("--repetition", type=int, default=1)
    c = sub.choices["campaign"]
    c.add_argument("--scenario", action="append", required=True, choices=list(results.STATES))
    c.add_argument("--repetitions", type=int, default=5)
    c.add_argument("--arm", action="append", choices=list(SCHEDULER))
    a = p.parse_args(argv)
    with open(a.cluster) as fh:
        spec = json.load(fh)
    # The host keys hack/provision.py put on the nodes, next to its file.
    known = os.path.join(os.path.dirname(os.path.abspath(a.cluster)), "known_hosts")
    cluster = Cluster(spec, node_exec=(lambda n, cmd: _ssh(n, cmd, known)) if os.path.exists(known) else None)
    os.makedirs(a.out, exist_ok=True)
    if a.cmd == "run":
        print(run(cluster, a.arm, a.granularity, a.scenario, a.seed, a.repetition, a.store_state,
                  a.gap, a.replicas, a.out, a.timeout))
        return 0
    kind = cluster.kind()
    runs = plan(a.scenario, a.repetitions, a.seed, cluster.spec["runtime"], a.arm, kind)
    if not runs:
        p.error(f"no --arm runs on this {kind} cluster on {cluster.spec['runtime']}")
    failed = 0
    try:
        for arm, g, scenario, rep in runs:
            state = a.store_state if scenario == "burst" else None
            try:
                print(run(cluster, arm, g, scenario, a.seed * 1000 + rep, rep, state, a.gap, a.replicas,
                          a.out, a.timeout), flush=True)
            except Exception as e:  # one failed run does not stop the campaign
                failed += 1
                print(f"FAILED {arm} {g} {scenario} r{rep}: {e}", file=sys.stderr, flush=True)
    finally:
        if cluster.spec["shaped_mbps"] is not None:
            failed += unshape(cluster)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
