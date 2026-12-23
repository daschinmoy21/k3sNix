#!/usr/bin/env python3
"""Provision a benchmark cluster on GCP or netcup (#62).

    hack/provision.py gcp-create NAME --project P --zone Z [--machine-type T]
        [--workers 3] --ssh-key FILE [--arm A] [--runtime R]
    hack/provision.py netcup-init NAME --server NAME=IP --worker NAME=IP ...
        --ssh-key FILE [--arm A] [--runtime R]
    hack/provision.py install NAME
    hack/provision.py switch NAME [--arm A] [--runtime R]
    hack/provision.py measure NAME
    hack/provision.py tunnel NAME
    hack/provision.py gcp-delete NAME

Everything about a cluster lives in clusters/NAME/ (git-ignored):
cluster.json, which is also hack/harness.py's cluster file; keys/ with the
join token, WireGuard keys and SSH host keys (mode 0600, copied to the nodes
by nixos-anywhere, never into the Nix store); known_hosts pinning those host
keys; flake/, which builds each node from this repository's
lib.clusterNodes and holds nothing secret; and the kubeconfig.

  gcp-create   n2 VMs in one zone, standard provisioning (no spot), Debian
               until install replaces it; the cluster runs on the VPC's
               internal IPs. Needs a configured gcloud.
  netcup-init  writes the cluster file for VPS nodes that already run a
               Linux with root SSH; the cluster runs over WireGuard
               (10.70.0.0/24), one VPS per node.
  install      nixos-anywhere on every node (it wipes the disk), then waits
               for every node to be Ready and fetches the kubeconfig.
  switch       rebuilds every node for another arm or runtime and relabels
               them, since K3s applies --node-label only when a node joins.
  measure      ping and iperf3 between every pair of nodes over the private
               network; records the median RTT and the lowest bandwidth.
  deploy       applies the components of the cluster's arm from deploy/ (the
               images and the origin are part of the nodes); run it after
               install and after every switch.
  tunnel       forwards localhost:6443 to the API server, which listens only
               on the private network; then KUBECONFIG=clusters/NAME/kubeconfig.
  gcp-delete   deletes every VM of the cluster that exists, so also after a
               create that failed halfway; the directory stays for its results.

Standard library only; run it with python3 -I from `nix develop`.
"""

import argparse
import contextlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import statistics
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLUSTERS = os.path.join(REPO, "clusters")
WG_NET = "10.70.0"
ARMS = ["vanilla", "lrscheduler", "lrscheduler-p2p", "default-hoststore", "k3snix"]
HOST_STORE = {"default-hoststore", "k3snix"}


def run(args, input=None, env=None, stream=False):
    """Run a command and return its stdout; tests replace this. stream lets
    a long tool's output through to the terminal instead."""
    try:
        return subprocess.run(args, input=input, capture_output=not stream, text=True, check=True,
                              env=env and {**os.environ, **env}).stdout or ""
    except subprocess.CalledProcessError as e:
        tail = "\n".join((e.stderr or "").strip().splitlines()[-20:])
        raise SystemExit(f"{shlex.join(args[:4])} ... failed ({e.returncode})" + (f":\n{tail}" if tail else ""))


def ssh_opts(c):
    """Only the host keys install put on the nodes are trusted."""
    return ["-o", f"UserKnownHostsFile={os.path.join(cluster_dir(c['name']), 'known_hosts')}",
            "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes"]


def answers(args):
    try:
        run(args)
        return True
    except SystemExit:
        return False


def install_target(c, n):
    """The login to install a node through, or None if it is installed.

    A finished node may still be rebooting, so no answer means wait. One
    stopped in the kexec installer has root but no longer its bootstrap user."""
    for _ in range(30):
        target = next((t for t in (n["bootstrap_ssh"], f"root@{n['public_ip']}") if answers(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", t, "true"])), None)
        # Asked last: a node that came up since then is not taken for a new one.
        if answers(["ssh", *ssh_opts(c), "-o", "ConnectTimeout=10", n["ssh"], "true"]):
            return None
        if target:
            return target
        time.sleep(5)
    raise SystemExit(f"{n['name']} ({n['public_ip']}) answers no SSH login")


def ssh(c, node, command, input=None):
    return run(["ssh", *ssh_opts(c), node["ssh"], command], input=input)


def cluster_dir(name):
    return os.path.join(CLUSTERS, name)


def load(name):
    with open(os.path.join(cluster_dir(name), "cluster.json")) as fh:
        return json.load(fh)


def save(cluster):
    d = cluster_dir(cluster["name"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "cluster.json"), "w") as fh:
        json.dump(cluster, fh, indent=1)
        fh.write("\n")


def secret(path, value):
    """Write a secret once, readable by the owner only; return its content."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(value)
    with open(path) as fh:
        return fh.read()


def new_cluster(name, provider, ssh_key, arm, runtime, workloads="bench"):
    if os.path.exists(os.path.join(cluster_dir(name), "cluster.json")):
        raise SystemExit(f"clusters/{name} exists; delete it or pick another name")
    with open(ssh_key) as fh:
        key = fh.read().strip()
    if not key.startswith("ssh-"):
        raise SystemExit(f"{ssh_key}: not a public key")
    catalog = run(["nix", "build", "--no-link", "--print-out-paths",
                   f"{REPO}#{'closures-bench' if workloads == 'bench' else 'closures'}"]).strip()
    return {
        "name": name, "provider": provider, "arm": arm, "runtime": runtime, "workloads": workloads,
        "catalog": f"{catalog}/manifests", "registry": None, "ssh_keys": [key],
        "rtt_ms": None, "bandwidth_mbps": None, "shaped_mbps": None, "links": [], "nodes": [],
    }


def finish(cluster):
    server = next(n for n in cluster["nodes"] if not n["worker"])
    cluster["registry"] = f"{server['private_ip']}:5000"
    save(cluster)
    return cluster


# The default VPC's internal range (auto mode) and what the nodes need open
# in it: nix/node.nix's private ports and iperf3 for measure.
GCP_INTERNAL = "10.128.0.0/9"
GCP_PRIVATE_PORTS = [("tcp", 6443), ("tcp", 10250), ("tcp", 9860), ("tcp", 5000), ("tcp", 5001),
                     ("tcp", 5201), ("udp", 8472)]


def firewall_gaps(rules):
    """What the default VPC's ingress rules leave closed: SSH from anywhere
    and the nodes' private ports from the internal range."""
    def opens(proto, port, src):
        for r in rules:
            if r.get("disabled") or r.get("direction", "INGRESS") != "INGRESS":
                continue
            if not any(ipaddress.ip_network(s).supernet_of(ipaddress.ip_network(src)) for s in r.get("sourceRanges", [])):
                continue
            for x in r.get("allowed", []):
                ranges = [p.partition("-") for p in x.get("ports", ["0-65535"])]
                if x["IPProtocol"] in ("all", proto) and any(int(lo) <= port <= int(hi or lo) for lo, _, hi in ranges):
                    return True
        return False
    gaps = [] if opens("tcp", 22, "0.0.0.0/0") else ["tcp:22 from 0.0.0.0/0"]
    return gaps + [f"{p}:{n} from {GCP_INTERNAL}" for p, n in GCP_PRIVATE_PORTS if not opens(p, n, GCP_INTERNAL)]


def gcp_create(a):
    # Checked before anything is billed: a project without the default
    # VPC's rules makes VMs that never join.
    rules = json.loads(run(["gcloud", "compute", "firewall-rules", "list", f"--project={a.project}",
                            "--filter=network~/networks/default$", "--format=json"]))
    gaps = firewall_gaps(rules)
    if gaps:
        raise SystemExit(f"the default VPC of {a.project} does not open {', '.join(gaps)}; "
                         "add ingress rules for them (default-allow-internal and default-allow-ssh do)")
    c = new_cluster(a.name, "gcp", a.ssh_key, a.arm, a.runtime)
    names = [f"{a.name}-server"] + [f"{a.name}-w{i}" for i in range(1, a.workers + 1)]
    # Debian's guest agent makes this user, with sudo, for nixos-anywhere.
    c["gcp"] = {"project": a.project, "zone": a.zone, "machine_type": a.machine_type}
    # Saved first: if create fails halfway, gcp-delete still finds the VMs.
    save(c)
    try:
        vms = json.loads(run([
            "gcloud", "compute", "instances", "create", *names, f"--project={a.project}", f"--zone={a.zone}",
            f"--machine-type={a.machine_type}", "--provisioning-model=STANDARD",
            "--image-family=debian-12", "--image-project=debian-cloud", "--boot-disk-size=50GB",
            f"--metadata=ssh-keys=k3snix:{c['ssh_keys'][0]}", "--format=json"]))
    except SystemExit as e:
        raise SystemExit(f"{e}\nsome VMs may exist and are billed: hack/provision.py gcp-delete {a.name}")
    by_name = {v["name"]: v for v in vms}
    for i, n in enumerate(names):
        nic = by_name[n]["networkInterfaces"][0]
        public = nic["accessConfigs"][0]["natIP"]
        c["nodes"].append({"name": n, "worker": i > 0, "public_ip": public,
                           "private_ip": nic["networkIP"], "ssh": f"root@{public}",
                           "bootstrap_ssh": f"k3snix@{public}", "wg_public_key": None,
                           "cpus": None, "memory_mib": None})
    finish(c)
    print(f"clusters/{a.name}: {len(names)} VMs in {a.zone}; next: install {a.name}")


def gcp_delete(a):
    c = load(a.name)
    g = c["gcp"]
    where = [f"--project={g['project']}", f"--zone={g['zone']}"]
    # What exists, so a cluster whose create failed halfway is cleaned up too.
    names = run(["gcloud", "compute", "instances", "list", *where, f"--filter=name~^{a.name}-(server|w[0-9]+)$",
                 "--format=value(name)"]).split()
    if names:
        run(["gcloud", "compute", "instances", "delete", *names, *where, "--quiet"], stream=True)
    print(f"deleted {len(names)} VMs; clusters/{a.name} keeps the results")


def host(arg):
    name, _, ip = arg.partition("=")
    if not name or not ip:
        raise argparse.ArgumentTypeError(f"{arg!r}: expected NAME=IP")
    return name, ip


def netcup_init(a):
    if len(a.worker) < 3:
        raise SystemExit("a cluster needs at least three workers (docs/evaluation.md, Clusters)")
    c = new_cluster(a.name, "netcup", a.ssh_key, a.arm, a.runtime)
    keys = os.path.join(cluster_dir(a.name), "keys")
    for i, (n, ip) in enumerate([a.server, *a.worker]):
        private = secret(os.path.join(keys, f"{n}.wg"), run(["wg", "genkey"]).strip() + "\n")
        c["nodes"].append({"name": n, "worker": i > 0, "public_ip": ip, "private_ip": f"{WG_NET}.{i + 1}",
                           "ssh": f"root@{ip}", "bootstrap_ssh": f"root@{ip}",
                           "wg_public_key": run(["wg", "pubkey"], input=private).strip(),
                           "cpus": None, "memory_mib": None})
    finish(c)
    print(f"clusters/{a.name}: {len(c['nodes'])} nodes over WireGuard; next: install {a.name}")


def write_flake(c):
    """The cluster's flake, in a directory of its own so that no secret is
    copied into the store with it: this repository's nodes (tracked files
    only, so not clusters/), from a copy of cluster.json."""
    d = os.path.join(cluster_dir(c["name"]), "flake")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "cluster.json"), "w") as fh:
        json.dump(c, fh, indent=1)
    with open(os.path.join(d, "flake.nix"), "w") as fh:
        fh.write(f"""# Written by hack/provision.py; the nodes come from cluster.json.
{{
  inputs.k3snix.url = "git+file://{REPO}";
  outputs = {{ k3snix, ... }}: {{
    nixosConfigurations = k3snix.lib.clusterNodes (builtins.fromJSON (builtins.readFile ./cluster.json));
  }};
}}
""")
    # A lock pins this repository at the first install, so a later switch
    # would build old code. Its own flake.lock pins everything else.
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(d, "flake.lock"))
    return f"path:{d}"


def install(a):
    c = load(a.name)
    d = cluster_dir(c["name"])
    keys = os.path.join(d, "keys")
    token = secret(os.path.join(keys, "token"), secrets.token_hex(32) + "\n")
    flake = write_flake(c)
    known = []
    for n in c["nodes"]:
        # Copied to the node's disk by nixos-anywhere, not into the store.
        extra = os.path.join(d, "extra", n["name"])
        secret(os.path.join(extra, "var/lib/k3snix/token"), token)
        if c["provider"] == "netcup":
            secret(os.path.join(extra, "var/lib/k3snix/wg.key"), secret(os.path.join(keys, f"{n['name']}.wg"), ""))
        host_key = os.path.join(keys, f"{n['name']}.host")
        if not os.path.exists(host_key):
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", n["name"], "-f", host_key])
        secret(os.path.join(extra, "etc/ssh/ssh_host_ed25519_key"), secret(host_key, ""))
        with open(host_key + ".pub") as fh:
            known.append(f"{n['public_ip']} {' '.join(fh.read().split()[:2])}\n")
        # tar copies these directories' modes onto the node, "." onto /:
        # never let a strict local umask make /, /etc or /var private.
        for root, _, _ in os.walk(extra):
            os.chmod(root, 0o755)
    with open(os.path.join(d, "known_hosts"), "w") as fh:
        fh.writelines(known)
    for n in c["nodes"]:
        target = install_target(c, n)
        if not target:
            print(f"{n['name']} is already installed", flush=True)
            continue
        print(f"installing {n['name']} ({n['public_ip']}) as {target} ...", flush=True)
        run(["nixos-anywhere", "--flake", f"{flake}#{n['name']}", "--extra-files",
             os.path.join(d, "extra", n["name"]), "--target-host", target], stream=True)
    for n in c["nodes"]:
        # nixos-anywhere returns while the node it installed still reboots.
        for _ in range(60):
            if answers(["ssh", *ssh_opts(c), "-o", "ConnectTimeout=10", n["ssh"], "true"]):
                break
            time.sleep(5)
        else:
            raise SystemExit(f"{n['name']} did not come back after its install; rerun install {c['name']}")
        n["cpus"] = int(ssh(c, n, "nproc"))
        n["memory_mib"] = int(re.search(r"MemTotal:\s+(\d+)", ssh(c, n, "cat /proc/meminfo")).group(1)) // 1024
    save(c)
    server = next(n for n in c["nodes"] if not n["worker"])
    wait_ready(c, server)
    with open(os.path.join(d, "kubeconfig"), "w") as fh:
        # It names https://127.0.0.1:6443, which `tunnel` forwards.
        fh.write(ssh(c, server, "cat /etc/rancher/k3s/k3s.yaml"))
    os.chmod(os.path.join(d, "kubeconfig"), 0o600)
    print(f"clusters/{c['name']}: every node Ready; next: measure {c['name']}, deploy {c['name']}")


def wait_ready(c, server, timeout=900, sleep=time.sleep):
    want = len(c["nodes"])
    for _ in range(timeout // 10):
        try:
            out = ssh(c, server, "k3s kubectl get nodes --no-headers")
        except SystemExit:  # not up yet
            out = ""
        if sum(line.split()[1:2] == ["Ready"] for line in out.splitlines()) == want:
            return
        sleep(10)
    raise SystemExit(f"{c['name']}: not every node Ready after {timeout} s")


def switch(a):
    c = load(a.name)
    c["arm"], c["runtime"] = a.arm or c["arm"], a.runtime or c["runtime"]
    if c["arm"] == "lrscheduler-p2p" and c["runtime"] != "containerd":
        raise SystemExit("lrscheduler-p2p needs the containerd runtime")
    save(c)
    flake = write_flake(c)
    server = next(n for n in c["nodes"] if not n["worker"])
    for n in [server] + [n for n in c["nodes"] if n["worker"]]:
        print(f"switching {n['name']} ...", flush=True)
        run(["nixos-rebuild", "switch", "--flake", f"{flake}#{n['name']}", "--target-host", n["ssh"]],
            env={"NIX_SSHOPTS": shlex.join(ssh_opts(c))}, stream=True)
    ssh(c, server, "k3s kubectl label nodes --all --overwrite "
                f"k3snix.io/arm={shlex.quote(c['arm'])} k3snix.io/runtime={shlex.quote(c['runtime'])}")
    wait_ready(c, server)
    print(f"clusters/{c['name']}: {c['arm']} on {c['runtime']}")


TOLERATIONS = """\
      tolerations:
        - key: node-role.kubernetes.io/control-plane
          operator: Exists
          effect: NoSchedule
        - key: node-role.kubernetes.io/master
          operator: Exists
          effect: NoSchedule
"""


def manifest(path, *swaps):
    """A file of deploy/ with each (old, new) replaced; old must be there."""
    with open(os.path.join(REPO, "deploy", path)) as fh:
        text = fh.read()
    for old, new in swaps:
        if text.count(old) != 1:
            raise SystemExit(f"deploy/{path} changed: expected {old!r} once")
        text = text.replace(old, new)
    return text


def components(c, kubernetes):
    """The manifests the cluster's arm needs, as one YAML stream."""
    server = next(n for n in c["nodes"] if not n["worker"])
    docs = [manifest("00-namespace.yaml"),
            manifest("32-lrscheduler.yaml", ("value: REGISTRY", f"value: {c['registry']}"))]
    if c["arm"] in HOST_STORE:
        data = {}
        for f in sorted(os.listdir(c["catalog"])):
            with open(os.path.join(c["catalog"], f)) as fh:
                data[f] = fh.read()
        docs += [json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "data": data,
                             "metadata": {"name": name, "namespace": "k3snix"}})
                 for name in ("k3snix-catalog", "k3snix-scheduler-catalog")]
        docs += [
            # Not on the server: its store holds the origin's closures, which
            # an agent there would serve as peer bytes.
            manifest("nix-node/10-agent-daemonset.yaml", (TOLERATIONS, ""),
                     ("http://k3snix-origin.k3snix.svc.cluster.local:9877", f"http://{server['private_ip']}:9877")),
            manifest("30-extender.yaml", ("image: k3snix:dev", "image: k3snix:nix")),
            # A scheduler newer than the API server never becomes ready.
            manifest("31-scheduler.yaml", ("kube-scheduler:v1.32.5", f"kube-scheduler:{kubernetes}")),
        ]
    return "\n---\n".join(docs)


def deploy(a):
    c = load(a.name)
    server = next(n for n in c["nodes"] if not n["worker"])
    kubectl = "k3s kubectl -n k3snix"
    # v1.36.4+k3s1 is upstream's v1.36.4.
    version = json.loads(ssh(c, server, f"{kubectl} version -o json"))["serverVersion"]["gitVersion"].split("+")[0]
    if c["arm"] not in HOST_STORE:
        # Left from a host-store arm, they would run beside the measurements.
        ssh(c, server, f"{kubectl} delete --ignore-not-found ds/k3snix-agent deploy/k3snix-extender deploy/k3snix-scheduler")
    # Without -n: a scheduler's role binding is in kube-system.
    ssh(c, server, "k3s kubectl apply -f -", input=components(c, version))
    # Restarted, since nothing reloads a changed catalog or image.
    kinds = "deploy ds" if c["arm"] in HOST_STORE else "deploy"
    for kind in kinds.split():
        ssh(c, server, f"{kubectl} rollout restart {kind}")
        ssh(c, server, f"for d in $({kubectl} get {kind} -o name); do "
                       f"{kubectl} rollout status --timeout=300s $d || exit 1; done")
    print(f"clusters/{c['name']}: components of {c['arm']} are running")


def measure(a):
    c = load(a.name)
    links = []
    nodes = c["nodes"]
    for i, x in enumerate(nodes):
        for y in nodes[i + 1:]:
            ping = ssh(c, x, f"ping -c 20 -i 0.2 -q {y['private_ip']}")
            rtt = float(re.search(r"= [\d.]+/([\d.]+)/", ping).group(1))
            ssh(c, y, "iperf3 -s -1 -D && sleep 1")
            bps = json.loads(ssh(c, x, f"iperf3 -c {y['private_ip']} -t 5 -J"))["end"]["sum_received"]["bits_per_second"]
            links.append({"a": x["name"], "b": y["name"], "rtt_ms": rtt, "mbps": round(bps / 1e6, 1)})
            print(f"{x['name']} - {y['name']}: {rtt} ms, {links[-1]['mbps']} Mbps", flush=True)
    c["links"] = links
    c["rtt_ms"] = round(statistics.median(link["rtt_ms"] for link in links), 3)
    c["bandwidth_mbps"] = min(link["mbps"] for link in links)
    c["measured"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save(c)
    print(f"clusters/{c['name']}: rtt {c['rtt_ms']} ms (median), bandwidth {c['bandwidth_mbps']} Mbps (lowest)")


def tunnel(a):
    c = load(a.name)
    server = next(n for n in c["nodes"] if not n["worker"])
    print(f"forwarding localhost:6443 to {server['name']}; KUBECONFIG={cluster_dir(c['name'])}/kubeconfig")
    os.execvp("ssh", ["ssh", *ssh_opts(c), "-N", "-L", f"6443:{server['private_ip']}:6443", server["ssh"]])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def new(name, fn):
        s = sub.add_parser(name)
        s.add_argument("name")
        s.set_defaults(fn=fn)
        return s

    for name, fn in [("gcp-create", gcp_create), ("netcup-init", netcup_init)]:
        s = new(name, fn)
        s.add_argument("--ssh-key", required=True, help="public key file, for root on every node")
        s.add_argument("--arm", default="k3snix", choices=ARMS)
        s.add_argument("--runtime", default="containerd", choices=["containerd", "docker"])
    g = sub.choices["gcp-create"]
    g.add_argument("--project", required=True)
    g.add_argument("--zone", required=True)
    g.add_argument("--machine-type", default="n2-standard-4")
    g.add_argument("--workers", type=int, default=3)
    nc = sub.choices["netcup-init"]
    nc.add_argument("--server", type=host, required=True)
    nc.add_argument("--worker", type=host, action="append", required=True)
    s = new("switch", switch)
    s.add_argument("--arm", choices=ARMS)
    s.add_argument("--runtime", choices=["containerd", "docker"])
    for name, fn in [("install", install), ("measure", measure), ("deploy", deploy), ("tunnel", tunnel), ("gcp-delete", gcp_delete)]:
        new(name, fn)
    a = p.parse_args(argv)
    if getattr(a, "workers", 3) < 3:
        p.error("a cluster needs at least three workers (docs/evaluation.md, Clusters)")
    a.fn(a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
