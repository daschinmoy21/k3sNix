#!/usr/bin/env python3
"""Tests for hack/provision.py that need no cloud and no machines: every
command goes to a fake that answers as gcloud, wg, ssh and the nodes would.

    python3 -I hack/provision_test.py
"""

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import provision  # noqa: E402

REAL_RUN = provision.run

def read(path):
    with open(path) as fh:
        return fh.read()


KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyForTheTests test"



# The rules GCP makes with an auto-mode default VPC.
DEFAULT_VPC_RULES = [
    {"name": "default-allow-internal", "direction": "INGRESS", "sourceRanges": ["10.128.0.0/9"],
     "allowed": [{"IPProtocol": "tcp", "ports": ["0-65535"]}, {"IPProtocol": "udp", "ports": ["0-65535"]},
                 {"IPProtocol": "icmp"}]},
    {"name": "default-allow-ssh", "direction": "INGRESS", "sourceRanges": ["0.0.0.0/0"],
     "allowed": [{"IPProtocol": "tcp", "ports": ["22"]}]},
]

class Fake:
    """Records commands; answers like the tools and the nodes."""

    def __init__(self, fail_create=False):
        self.calls, self.fail_create, self.vms = [], fail_create, []
        self.rules = DEFAULT_VPC_RULES
        # Hosts that answer on their pinned key, and hosts whose bootstrap
        # login is gone because an install stopped in the kexec installer.
        self.installed, self.in_installer = set(), set()
        self.rebooting = {}  # host: how many more logins fail while it reboots

    def __call__(self, args, input=None, env=None, stream=False):
        self.calls.append((args, env))
        cmd = args[0]
        if cmd == "nix":
            return "/nix/store/" + "c" * 32 + "-closure-manifests-bench\n"
        if cmd == "gcloud" and args[2:4] == ["firewall-rules", "list"]:
            return json.dumps(self.rules)
        if cmd == "gcloud" and args[2:4] == ["instances", "create"]:
            names = [a for a in args[4:] if not a.startswith("--")]
            if self.fail_create:  # quota ran out after two VMs
                self.vms = names[:2]
                raise SystemExit("gcloud compute instances create ... failed (1):\nQuota 'N2_CPUS' exceeded")
            self.vms = names
            return json.dumps([{"name": n, "networkInterfaces": [
                {"networkIP": f"10.128.0.{i + 2}", "accessConfigs": [{"natIP": f"203.0.113.{i + 10}"}]}]}
                for i, n in enumerate(names)])
        if cmd == "gcloud" and args[2:4] == ["instances", "list"]:
            return "\n".join(self.vms) + "\n"
        if cmd == "wg":
            return "PRIVATE\n" if args[1] == "genkey" else f"PUB-{input.strip()}-{len(self.calls)}\n"
        if cmd == "ssh-keygen":
            path = args[args.index("-f") + 1]
            for f, text in [(path, "HOSTKEY\n"), (path + ".pub", f"ssh-ed25519 AAAA{os.path.basename(path)} c\n")]:
                with open(f, "w") as fh:
                    fh.write(text)
            return ""
        if cmd == "nixos-anywhere":
            self.installed.add(args[args.index("--target-host") + 1].split("@")[1])
            return ""
        if cmd == "ssh":
            remote, (user, host) = args[-1], args[-2].split("@")
            if input is not None:
                self.applied = input
            if remote.endswith("version -o json"):
                return json.dumps({"serverVersion": {"gitVersion": "v1.36.4+k3s1"}})
            if self.rebooting.get(host):
                self.rebooting[host] -= 1
                raise SystemExit("ssh: connect to host port 22: Connection timed out")
            if remote == "true" and ("StrictHostKeyChecking=yes" in args and host not in self.installed
                                     or "StrictHostKeyChecking=yes" not in args and user != "root" and host in self.in_installer):
                raise SystemExit("ssh ... failed (255)")
            if remote == "nproc":
                return "4\n"
            if remote.startswith("cat /proc/meminfo"):
                return "MemTotal:       16384000 kB\n"
            if remote.startswith("k3s kubectl get nodes"):
                return "".join(f"n{i} Ready <none> 1m v1.36\n" for i in range(4))
            if remote.startswith("cat /etc/rancher"):
                return "apiVersion: v1\n"
            if remote.startswith("ping"):
                host = remote.split()[-1]
                return f"rtt min/avg/max/mdev = 0.1/{0.2 + int(host.split('.')[-1]) / 10}/0.9/0.05 ms\n"
            if remote.startswith("iperf3 -c"):
                host = remote.split()[2]
                return json.dumps({"end": {"sum_received": {"bits_per_second": 1e9 * int(host.split('.')[-1])}}})
            return ""
        return ""


class Provision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key = os.path.join(self.tmp, "id.pub")
        with open(self.key, "w") as fh:
            fh.write(KEY + "\n")
        self.fake = Fake()
        patches = {"run": self.fake, "CLUSTERS": os.path.join(self.tmp, "clusters")}
        old = {k: getattr(provision, k) for k in patches}
        for k, v in patches.items():
            setattr(provision, k, v)
        self.addCleanup(lambda: [setattr(provision, k, v) for k, v in old.items()])
        self.addCleanup(setattr, provision.time, "sleep", provision.time.sleep)
        provision.time.sleep = lambda s: None

    def main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return provision.main(list(args))

    def cluster(self, name):
        return provision.load(name)

    def commands(self, tool):
        return [a for a, _ in self.fake.calls if a[0] == tool]

    def test_gcp_create_makes_standard_n2_vms_in_one_zone(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "europe-west3-a", "--ssh-key", self.key)
        rules, create = self.commands("gcloud")[:2]
        self.assertEqual(rules[2:5], ["firewall-rules", "list", "--project=p"])
        self.assertIn("--provisioning-model=STANDARD", create)
        self.assertIn("--machine-type=n2-standard-4", create)
        self.assertIn("--zone=europe-west3-a", create)
        self.assertNotIn("--preemptible", create)
        self.assertEqual([a for a in create[4:] if not a.startswith("--")], ["g-server", "g-w1", "g-w2", "g-w3"])
        c = self.cluster("g")
        self.assertEqual(c["registry"], "10.128.0.2:5000")  # the server's internal IP
        self.assertEqual([(n["worker"], n["private_ip"]) for n in c["nodes"]][:2],
                         [(False, "10.128.0.2"), (True, "10.128.0.3")])
        self.assertEqual(c["nodes"][0]["bootstrap_ssh"], "k3snix@203.0.113.10")
        self.assertEqual(c["ssh_keys"], [KEY])
        self.assertTrue(c["catalog"].endswith("-closure-manifests-bench/manifests"))

    def test_too_few_workers_or_an_existing_name_is_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--workers", "2", "--ssh-key", self.key)
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        with self.assertRaisesRegex(SystemExit, "exists"):
            self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)

    def test_netcup_nodes_get_wireguard_addresses_and_private_keys(self):
        self.main("netcup-init", "n", "--server", "s=198.51.100.1", "--worker", "a=198.51.100.2",
                  "--worker", "b=198.51.100.3", "--worker", "c=198.51.100.4", "--ssh-key", self.key)
        c = self.cluster("n")
        self.assertEqual([n["private_ip"] for n in c["nodes"]], ["10.70.0.1", "10.70.0.2", "10.70.0.3", "10.70.0.4"])
        self.assertEqual(c["registry"], "10.70.0.1:5000")
        self.assertTrue(all(n["wg_public_key"].startswith("PUB-PRIVATE") for n in c["nodes"]))
        key = os.path.join(provision.cluster_dir("n"), "keys", "s.wg")
        self.assertEqual(stat.S_IMODE(os.stat(key).st_mode), 0o600)
        self.assertNotIn("PRIVATE\n", json.dumps(c))

    def test_install_keeps_secrets_out_of_the_flake_and_pins_host_keys(self):
        self.main("netcup-init", "n", "--server", "s=198.51.100.1", "--worker", "a=198.51.100.2",
                  "--worker", "b=198.51.100.3", "--worker", "c=198.51.100.4", "--ssh-key", self.key)
        old = os.umask(0o077)  # a strict umask must not reach the node's /
        try:
            self.main("install", "n")
        finally:
            os.umask(old)
        d = provision.cluster_dir("n")
        for root, _, _ in os.walk(os.path.join(d, "extra", "a")):
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o755, root)
        # The flake directory is copied into the store: nothing secret in it.
        self.assertEqual(sorted(os.listdir(os.path.join(d, "flake"))), ["cluster.json", "flake.nix"])
        flake = read(os.path.join(d, "flake", "flake.nix"))
        self.assertIn(f'"git+file://{provision.REPO}"', flake)
        for f in ["var/lib/k3snix/token", "var/lib/k3snix/wg.key", "etc/ssh/ssh_host_ed25519_key"]:
            path = os.path.join(d, "extra", "a", f)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, f)
        self.assertEqual(read(os.path.join(d, "extra", "a", "var/lib/k3snix/wg.key")), "PRIVATE\n")
        installs = self.commands("nixos-anywhere")
        self.assertEqual([a[a.index("--target-host") + 1] for a in installs],
                         [f"root@198.51.100.{i}" for i in range(1, 5)])
        self.assertEqual(installs[0][2], f"path:{d}/flake#s")
        known = read(os.path.join(d, "known_hosts")).splitlines()
        self.assertEqual(known[0], "198.51.100.1 ssh-ed25519 AAAAs.host")
        for args in self.commands("ssh"):
            if args[-1] != "true":  # only the bootstrap login probe runs before the host key is known
                self.assertIn("StrictHostKeyChecking=yes", args)
        c = self.cluster("n")
        self.assertEqual((c["nodes"][0]["cpus"], c["nodes"][0]["memory_mib"]), (4, 16000))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, "kubeconfig")).st_mode), 0o600)

    def test_install_resumes_after_an_interrupted_run(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.fake.installed.add("203.0.113.10")  # the server finished
        self.fake.in_installer.add("203.0.113.11")  # w1 stopped in the kexec installer
        self.main("install", "g")
        self.assertEqual([a[a.index("--target-host") + 1] for a in self.commands("nixos-anywhere")],
                         ["root@203.0.113.11", "k3snix@203.0.113.12", "k3snix@203.0.113.13"])
        for args in self.commands("ssh"):
            self.assertIn("BatchMode=yes", args)  # never stop at a password prompt

    def test_install_does_not_reinstall_a_finished_node_that_is_rebooting(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.fake.installed.add("203.0.113.10")
        for failing in (3, 4):  # it comes back between two rounds, and within one
            self.fake.rebooting["203.0.113.10"] = failing
            self.main("install", "g")
            self.assertNotIn("203.0.113.10", " ".join(a[-1] for a in self.commands("nixos-anywhere")))

    def test_install_stops_at_a_node_that_never_answers(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.fake.rebooting["203.0.113.10"] = 10**6
        with self.assertRaisesRegex(SystemExit, "answers no SSH login"):
            self.main("install", "g")
        self.assertEqual(self.commands("nixos-anywhere"), [])

    def test_install_waits_for_the_last_node_to_come_back_from_its_reboot(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.fake.rebooting["203.0.113.13"] = 0
        real = self.fake.__call__

        def fake(args, input=None, env=None, stream=False):
            out = real(args, input, env, stream)
            if args[0] == "nixos-anywhere" and "203.0.113.13" in args[-1]:
                self.fake.rebooting["203.0.113.13"] = 3  # still rebooting when nixos-anywhere returns
            return out
        provision.run = fake
        self.main("install", "g")
        self.assertEqual(self.cluster("g")["nodes"][3]["cpus"], 4)

    def test_measure_records_median_rtt_and_lowest_bandwidth(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.main("measure", "g")
        c = self.cluster("g")
        self.assertEqual(len(c["links"]), 6)  # every pair of four nodes once
        # RTT to .N is 0.2 + N/10 ms; the pairs reach .3, .4 and .5.
        self.assertEqual(c["rtt_ms"], 0.65)
        self.assertEqual(c["bandwidth_mbps"], 3000.0)  # every link ends at .3 or above

    def test_switch_rebuilds_server_first_relabels_and_refuses_p2p_on_docker(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        with self.assertRaisesRegex(SystemExit, "containerd"):
            self.main("switch", "g", "--arm", "lrscheduler-p2p", "--runtime", "docker")
        self.assertEqual(self.cluster("g")["arm"], "k3snix")  # refused before saving
        self.main("switch", "g", "--arm", "vanilla")
        rebuilds = [(a, env) for a, env in self.fake.calls if a[0] == "nixos-rebuild"]
        self.assertEqual([a[a.index("--target-host") + 1] for a, _ in rebuilds][0], "root@203.0.113.10")
        self.assertIn("StrictHostKeyChecking=yes", rebuilds[0][1]["NIX_SSHOPTS"])
        self.assertTrue(any("k3snix.io/arm=vanilla" in a[-1] for a in self.commands("ssh")))
        self.assertEqual(self.cluster("g")["arm"], "vanilla")

    def test_switch_does_not_build_the_revision_of_the_first_install(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.main("switch", "g", "--arm", "vanilla")
        lock = os.path.join(provision.cluster_dir("g"), "flake", "flake.lock")
        with open(lock, "w") as fh:
            fh.write("{}")
        self.main("switch", "g", "--arm", "lrscheduler")
        self.assertFalse(os.path.exists(lock))

    def test_deploy_applies_what_the_arm_needs(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        c = self.cluster("g")
        c["catalog"] = os.path.join(self.tmp, "manifests")
        os.makedirs(c["catalog"])
        with open(os.path.join(c["catalog"], "a.json"), "w") as fh:
            fh.write('{"root": "/nix/store/x"}')
        provision.save(c)
        self.main("deploy", "g")
        out = self.fake.applied
        self.assertIn("-origin=http://10.128.0.2:9877\n", out)
        self.assertIn("value: 10.128.0.2:5000\n", out)
        self.assertIn("registry.k8s.io/kube-scheduler:v1.36.4\n", out)
        self.assertNotIn("k3snix:dev", out)
        # An agent on the server would serve the origin's paths as a peer.
        self.assertNotIn("tolerations", out)
        cms = [json.loads(d) for d in out.split("\n---\n") if d.startswith("{")]
        self.assertEqual([(m["metadata"]["name"], m["data"]) for m in cms],
                         [(n, {"a.json": '{"root": "/nix/store/x"}'}) for n in ("k3snix-catalog", "k3snix-scheduler-catalog")])
        self.assertFalse(any(" delete " in a[-1] for a in self.commands("ssh")))
        # Some objects are in kube-system, which -n k3snix would refuse.
        self.assertIn("k3s kubectl apply -f -", [a[-1] for a in self.commands("ssh")])

        self.main("switch", "g", "--arm", "vanilla")
        self.main("deploy", "g")
        self.assertIn("lrscheduler:nix", self.fake.applied)
        self.assertNotIn("k3snix-agent", self.fake.applied)
        self.assertTrue(any("delete --ignore-not-found ds/k3snix-agent" in a[-1] for a in self.commands("ssh")))

    def test_gcp_create_refuses_a_vpc_without_the_rules_before_making_vms(self):
        self.fake.rules = [r for r in DEFAULT_VPC_RULES if r["name"] != "default-allow-internal"]
        with self.assertRaisesRegex(SystemExit, "udp:8472 from 10.128.0.0/9"):
            self.main("gcp-create", "g", "--project", "p", "--zone", "europe-west3-a", "--ssh-key", self.key)
        self.assertEqual(self.commands("gcloud")[-1][2:4], ["firewall-rules", "list"])
        self.assertFalse(os.path.exists(provision.cluster_dir("g")))

    def test_firewall_gaps(self):
        self.assertEqual(provision.firewall_gaps(DEFAULT_VPC_RULES), [])
        # One "all" rule from a wider range covers everything; a disabled one nothing.
        wide = [{"sourceRanges": ["0.0.0.0/0"], "allowed": [{"IPProtocol": "all"}]}]
        self.assertEqual(provision.firewall_gaps(wide), [])
        self.assertEqual(len(provision.firewall_gaps([dict(wide[0], disabled=True)])), 8)
        narrow = [DEFAULT_VPC_RULES[1], dict(DEFAULT_VPC_RULES[0], allowed=[{"IPProtocol": "tcp", "ports": ["6443", "9000-9999"]}])]
        self.assertEqual(provision.firewall_gaps(narrow),
                         [f"{p}:{n} from 10.128.0.0/9" for p, n in
                          [("tcp", 10250), ("tcp", 5000), ("tcp", 5001), ("tcp", 5201), ("udp", 8472)]])

    def test_gcp_delete_deletes_every_vm(self):
        self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.main("gcp-delete", "g")
        listing, delete = self.commands("gcloud")[-2:]
        self.assertIn("--filter=name~^g-(server|w[0-9]+)$", listing)  # not another cluster's g-x-server
        self.assertEqual(delete[2:4], ["instances", "delete"])
        self.assertEqual([a for a in delete[4:] if not a.startswith("--")], ["g-server", "g-w1", "g-w2", "g-w3"])
        self.assertIn("--quiet", delete)

    def test_a_create_that_fails_halfway_can_still_be_deleted(self):
        self.fake.fail_create = True
        with self.assertRaisesRegex(SystemExit, "(?s)N2_CPUS.*gcp-delete g"):
            self.main("gcp-create", "g", "--project", "p", "--zone", "z", "--ssh-key", self.key)
        self.main("gcp-delete", "g")
        delete = self.commands("gcloud")[-1]
        self.assertEqual([a for a in delete[4:] if not a.startswith("--")], ["g-server", "g-w1"])

    def test_a_failed_command_shows_its_error(self):
        with self.assertRaisesRegex(SystemExit, "(?s)sh -c .*failed \\(3\\):\nboom"):
            REAL_RUN(["sh", "-c", "echo boom >&2; exit 3"])


if __name__ == "__main__":
    unittest.main()
