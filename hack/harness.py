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
     node, and restart the agents (#60; not on a P2P cluster, which has none);
  2. set up the store state: skew deploys the seed label as a real pod
     through the arm and deletes it; sharing, unrelated and a warm burst
     seed it on one worker, chosen by the seed so every arm gets the same;
  3. snapshot every node's store into DIR/snapshots/RUN/;
  4. replay hack/trace.py's trace and wait until every pod is Ready;
  5. write DIR/RUN.json in the k3snix-result/1 schema (hack/results.py).

campaign runs every arm the cluster supports, or the --arm ones, for each
scenario and repetition, in an order shuffled per repetition from the seed.
K3s's embedded registry mirror is cluster-wide, so B3 (lrscheduler-p2p)
needs a cluster of its own ("p2p": true, nodes with that arm) and runs
alone there; every other arm needs "p2p": false.

CLUSTER.json, for a cluster that already runs the k3snix components and
LRScheduler (deploy/):
  {"name", "runtime" (containerd|docker), "workloads" (bench|ci),
   "registry" (host:port), "catalog" (directory of <label>.json manifests),
   "rtt_ms", "bandwidth_mbps", "shaped_mbps" (null: unshaped),
   "p2p" (true: K3s's embedded registry mirror is on, nix/node.nix),
   "nodes": [{"name", "ssh" (user@host), "cpus", "memory_mib",
              "worker" (true: runs workload pods)}]}
kubectl uses the usual KUBECONFIG. Byte counts come from each host-store
pod's fetch reply; the OCI arms' bytes and the cluster metrics are null
until the registry's transfers are attributed per pod (#64). Standard
library only; run it with python3 -I.
"""

import argparse
import json
import os
import random
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import results  # noqa: E402

tr = results._trace
HOST_STORE = {"k3snix", "default-hoststore"}
P2P = "lrscheduler-p2p"
SCHEDULER = {"k3snix": "k3snix", "default-hoststore": "default-scheduler",
             "vanilla": "default-scheduler", "lrscheduler": "lrscheduler", P2P: "lrscheduler"}
LABEL = "k3snix.io/bench"
POLL_S = 0.25


class Cluster:
    """The cluster and how to reach it. kubectl(args, stdin=None) and
    node_exec(node, command) return stdout and raise on failure."""

    KEYS = {"name", "runtime", "workloads", "registry", "catalog", "rtt_ms", "bandwidth_mbps",
            "shaped_mbps", "p2p", "nodes"}
    NODE_KEYS = {"name", "ssh", "cpus", "memory_mib", "worker"}

    def __init__(self, spec, kubectl=None, node_exec=None):
        # Checked now, not when the result is written after a whole run.
        missing = sorted(self.KEYS - spec.keys())
        missing += [f"nodes[{i}].{k}" for i, n in enumerate(spec.get("nodes", []))
                    for k in sorted(self.NODE_KEYS - n.keys())]
        if missing:
            raise ValueError(f"cluster file: missing {', '.join(missing)} (use null for unmeasured values)")
        self.spec = spec
        self.kubectl = kubectl or _kubectl
        self.node_exec = node_exec or _ssh
        self.workers = sorted(n["name"] for n in spec["nodes"] if n.get("worker"))
        self._manifests = {}

    def root(self, label):
        if label not in self._manifests:
            with open(os.path.join(self.spec["catalog"], f"{label}.json")) as fh:
                self._manifests[label] = json.load(fh)
        return self._manifests[label]["root"]

    def store_state(self, node, *args):
        return self.node_exec(node, shlex.join(["k3snix-store-state", *args]))


def _kubectl(args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True,
                          check=True).stdout


def _ssh(node, command):
    return subprocess.run(["ssh", node["ssh"], command], capture_output=True, text=True,
                          check=True).stdout


def variants(runtime, arms=None, p2p=False):
    """Every (arm, granularity) to run: the arms of results.ARMS that run on
    runtime, exist yet and match the cluster's p2p, or the given ones."""
    out = []
    for arm, grans in results.ARMS.items():
        if arms and arm not in arms:
            continue
        if arm not in SCHEDULER or (arm in results.CONTAINERD_ONLY and runtime != "containerd") \
                or (arm == P2P) != p2p:
            continue
        out += [(arm, g) for g in grans]
    return out


def plan(scenarios, repetitions, seed, runtime, arms=None, p2p=False):
    """The campaign's runs in order: per repetition and scenario, every
    variant once, shuffled with a generator seeded by seed and repetition."""
    runs = []
    for rep in range(1, repetitions + 1):
        for scenario in scenarios:
            order = variants(runtime, arms, p2p)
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


def run_pods(cluster, arm, granularity, steps, run_id, timeout, clock=time.monotonic,
             sleep=time.sleep):
    """Submit steps at their times and poll until every pod is Ready or the
    timeout after the last submission passes. Returns {pod: (node,
    scheduling_s, ready_s)} measured from each pod's submission."""
    start = clock()
    submitted, seen = {}, {}
    pending = sorted(steps, key=lambda s: s["at"])
    deadline = None
    while True:
        now = clock() - start
        while pending and pending[0]["at"] <= now:
            s = pending.pop(0)
            cluster.kubectl(["apply", "-f", "-"],
                            pod_manifest(cluster, s["pod"], arm, granularity, s["label"], run_id))
            submitted[s["pod"]] = clock()
            seen[s["pod"]] = [None, None, None]
        if not pending and deadline is None:
            deadline = clock() + timeout
        pods = json.loads(cluster.kubectl(["get", "pods", "-l", f"{LABEL}-run={run_id}", "-o", "json"]))
        t = clock()
        for p in pods["items"]:
            name = p["metadata"]["name"]
            if name not in seen:
                continue
            node = p["spec"].get("nodeName")
            if node and seen[name][0] is None:
                seen[name][0], seen[name][1] = node, round(t - submitted[name], 3)
            if _ready(p) and seen[name][2] is None:
                seen[name][2] = round(t - submitted[name], 3)
        if not pending and all(v[2] is not None for v in seen.values()):
            break
        if deadline is not None and clock() > deadline:
            break
        sleep(POLL_S)
    return {k: tuple(v) for k, v in seen.items()}


def wait_ready(cluster, name, timeout=600):
    cluster.kubectl(["wait", "--for=condition=Ready", f"pod/{name}", f"--timeout={timeout}s"])


def reset(cluster):
    cluster.kubectl(["delete", "pods", "-l", f"{LABEL}=1", "--wait=true", "--ignore-not-found"])
    for n in cluster.spec["nodes"]:
        cluster.store_state(n, "reset")
    if cluster.spec["p2p"]:
        return
    # A restarted agent forgets the paths it held, and its NAR cache.
    cluster.kubectl(["-n", "k3snix", "rollout", "restart", "ds/k3snix-agent"])
    cluster.kubectl(["-n", "k3snix", "rollout", "status", "ds/k3snix-agent", "--timeout=300s"])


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


def run(cluster, arm, granularity, scenario, seed, repetition=1, store_state=None,
        gap=10.0, replicas=6, out=".", timeout=600, commit=None):
    if arm not in SCHEDULER:
        raise ValueError(f"{arm} is not runnable yet")
    if (arm == P2P) != cluster.spec["p2p"]:
        raise ValueError(f"{arm} cannot run on a cluster with p2p {cluster.spec['p2p']}")
    w = cluster.spec["workloads"]
    states = sorted(results.STATES[scenario])
    state = store_state or (states[0] if len(states) == 1 else "cold")
    if state not in results.STATES[scenario]:
        raise ValueError(f"{scenario} runs from {states}, not {state!r}")
    b = results.ARMS[arm].get(granularity)
    if b is None:
        raise ValueError(f"{granularity!r} is not a granularity of {arm}")
    run_id = f"{scenario}-{b.lower()}-{arm}-{granularity or 'none'}-r{repetition}-s{seed}"
    steps = tr.trace(scenario, seed, gap, replicas, w)
    # The mirror shares layers cluster-wide: a wrong "p2p" would skew B0-B3.
    # Every node or none: only the server's --embedded-registry turns it on.
    node_arms = cluster.kubectl(["get", "nodes", "-o",
                                 r"jsonpath={.items[*].metadata.labels.k3snix\.io/arm}"]).split()
    # An unlabelled node prints nothing, so count them too.
    if len(node_arms) != len(cluster.spec["nodes"]) or any((a == P2P) != cluster.spec["p2p"] for a in node_arms):
        raise ValueError(f"cluster file says p2p {cluster.spec['p2p']}, but the nodes run {sorted(set(node_arms))}")

    reset(cluster)
    seed_state(cluster, arm, granularity, scenario, state, seed, run_id)
    snaps = os.path.join(out, "snapshots", run_id)
    os.makedirs(snaps, exist_ok=True)
    for n in cluster.spec["nodes"]:
        with open(os.path.join(snaps, f"{n['name']}.json"), "w") as fh:
            fh.write(cluster.store_state(n, "snapshot"))
    measured = run_pods(cluster, arm, granularity, steps, run_id, timeout)

    pods = []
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
        pods.append(p)
    gapped = scenario != "burst" and len(tr.WORKLOADS[w]["trace"][scenario]) > 1
    spec = cluster.spec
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
            "repetition": repetition, "seed": seed, "commit": commit or _commit(),
        },
        "pods": pods,
        "cluster": {k: None for k in results.CLUSTER_KEYS},
    }
    results.validate(doc)
    path = os.path.join(out, f"{run_id}.json")
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=1)
    return path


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
        cluster = Cluster(json.load(fh))
    os.makedirs(a.out, exist_ok=True)
    if a.cmd == "run":
        print(run(cluster, a.arm, a.granularity, a.scenario, a.seed, a.repetition, a.store_state,
                  a.gap, a.replicas, a.out, a.timeout))
        return 0
    runs = plan(a.scenario, a.repetitions, a.seed, cluster.spec["runtime"], a.arm, cluster.spec["p2p"])
    if not runs:
        p.error("no --arm runs on this cluster (runtime, or p2p: B3 needs a cluster of its own)")
    failed = 0
    for arm, g, scenario, rep in runs:
        try:
            print(run(cluster, arm, g, scenario, a.seed, rep, a.store_state, a.gap, a.replicas, a.out, a.timeout),
                  flush=True)
        except Exception as e:  # one failed run does not stop the campaign
            failed += 1
            print(f"FAILED {arm} {g} {scenario} r{rep}: {e}", file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
