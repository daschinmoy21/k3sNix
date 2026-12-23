# Local VM cluster correctness pass (#54), once per runtime: one K3s server
# and three workers from nixosModules.node, an origin, and the k3snix
# components from deploy/ (agent DaemonSet for Nix nodes, extender, second
# kube-scheduler). Correctness only; no timings are reported from it.
#
# Arms on the same cluster, both host store:
#   k3snix             pods with schedulerName k3snix, placed by the extender
#   default-hoststore  pods with the default scheduler
#
# Checks, by counters and the extender's trace:
#   - a k3snix pod whose closure only the warm worker holds lands there,
#     scored 10 against 0; for hello, which every NixOS node mostly holds
#     already, the warm worker is missing none and the cold ones some
#   - a default-hoststore pod on a cold worker fetches hello from the warm
#     peer, not the origin
#   - hello and coreutils run under both arms from a read-only store
#   - the server's registry holds the fine and coarse image of every pinned
#     closure, and a worker pulls and runs both over plain HTTP (#57)
#   - every pod holds a root, the hello pods' roots keep hello through
#     nix-collect-garbage, and deleting those pods lets it collect hello.
#     Only hello tests the roots: every node's system closure roots
#     coreutils anyway
#   - hack/harness.py (#59) runs churn once on every arm this runtime has
#     (B0, B1, B2 coarse and fine, B4, B5), and every pod becomes Ready
#   - spec.md section 7 gates the unit tests cannot show (#63): the cold
#     worker ends holding the whole closure (5); a taint keeps a pod off
#     the warm node, and a burst does not pile onto it (9); with the
#     extender gone, k3snix pods still schedule (8)
#   - k3snix-shape (#65) holds the server's private link to a tc limit, and
#     lifting it restores the speed
#   - k3snix-store-state (#60) resets every worker to cold, re-pushes a
#     deleted image to the registry, seeds a closure and an image, and
#     snapshots what a real deploy (skew) leaves behind
#
#   nix build .#tests.cluster-containerd -L
#   nix build .#tests.cluster-docker -L
{
  pkgs,
  k3snix,
  imageNix,
  imageLrscheduler,
  closures,
  nodeModule,
  runtime,
}:
let
  lib = pkgs.lib;
  common = import ./common.nix { inherit pkgs k3snix closures; };

  # Pause, CoreDNS and the rest of K3s's own images; the VMs have no
  # registry access.
  airgap = pkgs.k3s.passthru.airgap-images-amd64-tar-zst;

  # The upstream scheduler of K3s's Kubernetes version (pkgs.k3s, 1.36):
  # nixpkgs' kube-scheduler is 1.37, and a scheduler newer than the API
  # server waits forever for informers it is not allowed to list.
  schedulerImage = pkgs.dockerTools.pullImage {
    imageName = "registry.k8s.io/kube-scheduler";
    imageDigest = "sha256:7d84d58f091f16399673c87ccf579de50ac6ede39a2d6b82946c2dd5d7838ffc";
    hash = "sha256-jMLKpEkBWq5m1woQMgnluIqwdTt2QR6Wra6taWnfG0I=";
    finalImageName = "registry.k8s.io/kube-scheduler";
    finalImageTag = "v1.36.4";
    os = "linux";
    arch = "amd64";
  };

  token = pkgs.writeText "k3s-token" "k3snix-test-token";

  k3sNode =
    role:
    { config, nodes, ... }:
    {
      imports = [ nodeModule ];
      k3snix.node = {
        enable = true;
        arm = "k3snix";
        inherit runtime role;
        tokenFile = token;
        privateInterface = "eth1";
        # eth0 is QEMU's user network, the same address on every VM.
        nodeIP = config.networking.primaryIPAddress;
        serverAddr = lib.optionalString (
          role == "agent"
        ) "https://${nodes.server.networking.primaryIPAddress}:6443";
        # The baseline images, served by the server.
        registry = "${nodes.server.networking.primaryIPAddress}:5000";
        serveRegistry = role == "server";
      };
      services.k3s.extraFlags = lib.optionals (role == "server") [
        "--disable local-storage,metrics-server"
        # Workloads run on the three workers only.
        "--node-taint node-role.kubernetes.io/control-plane=true:NoSchedule"
      ];
      services.k3s.images = lib.mkIf (runtime == "containerd") [
        airgap
        imageNix
        imageLrscheduler
        schedulerImage
      ];
      # K3s imports airgap images into its own containerd only.
      systemd.services.k3snix-images = lib.mkIf (runtime == "docker") {
        wantedBy = [ "k3s.service" ];
        before = [ "k3s.service" ];
        after = [ "docker.service" ];
        requires = [ "docker.service" ];
        serviceConfig.Type = "oneshot";
        serviceConfig.RemainAfterExit = true;
        path = [
          pkgs.docker
          pkgs.zstd
        ];
        script = ''
          zstd -dc ${airgap} | docker load
          docker load -i ${imageNix}
          docker load -i ${imageLrscheduler}
          docker load -i ${schedulerImage}
        '';
      };
      virtualisation.useNixStoreImage = true;
      virtualisation.writableStore = true;
      virtualisation.diskSize = 8192;
      virtualisation.memorySize = if role == "server" then 2048 else 1536;
      virtualisation.cores = 2;
      environment.systemPackages = [
        pkgs.curl
        pkgs.jq
      ];
    };
in
pkgs.testers.runNixOSTest {
  name = "k3snix-cluster-${runtime}";

  nodes = {
    origin = common.origin;
    server = {
      imports = [ (k3sNode "server") ];
      environment.etc."k3snix/namespace.yaml".source = ../../deploy/00-namespace.yaml;
      environment.etc."k3snix/agent.yaml".source = ../../deploy/nix-node/10-agent-daemonset.yaml;
      environment.etc."k3snix/extender.yaml".source = ../../deploy/30-extender.yaml;
      environment.etc."k3snix/scheduler.yaml".source = ../../deploy/31-scheduler.yaml;
      environment.etc."k3snix/lrscheduler.yaml".source = ../../deploy/32-lrscheduler.yaml;
      environment.etc."k3snix/pod.yaml".source = ../../deploy/examples/hello-hoststore.yaml;
    };
    worker1 = k3sNode "agent";
    worker2 = k3sNode "agent";
    worker3 = k3sNode "agent";
  };

  testScript = ''
    ${common.pythonHelpers}
    ${common.harnessHelpers}
    import re

    runtime = "${runtime}"
    workers = {m.name: m for m in [worker1, worker2, worker3]}
    roots = "/nix/var/nix/gcroots/k3snix"

    def kubectl(args):
        return server.succeed(f"kubectl {args}")

    def apply(text):
        server.succeed(f"kubectl apply -f - <<'EOF'\n{text}\nEOF")

    def metric(name, key):
        out = workers[name].succeed("curl -sSf http://127.0.0.1:9860/metrics")
        m = re.search(rf"^{key} (\d+)$", out, re.M)
        assert m, f"{key} missing from {name}'s metrics"
        return int(m.group(1))

    start_all()
    origin.wait_for_open_port(9877)
    server.wait_for_unit("k3s.service")
    server.wait_until_succeeds(
        "test $(kubectl get nodes --no-headers | grep -cw Ready) = 4", timeout=600)

    with subtest(f"four nodes on {runtime}, each on its own private address"):
        nodes = json.loads(kubectl("get nodes -o json"))["items"]
        for n in nodes:
            labels = n["metadata"]["labels"]
            assert labels["k3snix.io/runtime"] == runtime, labels
            assert n["status"]["nodeInfo"]["containerRuntimeVersion"].startswith(runtime), n["status"]["nodeInfo"]
        ips = {n["metadata"]["name"]: n["status"]["addresses"][0]["address"] for n in nodes}
        print(ips)
        assert len(set(ips.values())) == 4, ips

    manifests = copy_catalog(server)
    hello_root = manifests["share-a"]["root"]
    tools_root = manifests["share-b"]["root"]
    canary_root = manifests["unrelated-a"]["root"]
    # Outside every node's system closure, unlike hello and coreutils, so a
    # cold node is missing all of it and scores 0.
    placed_root = manifests["unrelated-b"]["root"]
    for w in workers.values():
        w.fail(f"test -e {hello_root}")

    with subtest("k3snix components run from deploy/"):
        origin_ip = origin.succeed("ip -4 -o addr show eth1").split()[3].split("/")[0]
        kubectl("apply -f /etc/k3snix/namespace.yaml")
        server.wait_until_succeeds("kubectl -n k3snix get serviceaccount default")
        for cm in ["k3snix-catalog", "k3snix-scheduler-catalog"]:
            kubectl(f"-n k3snix create configmap {cm} --from-file=/catalog")
        # No load reports (-load-interval=0): booting VMs on a CI runner pass
        # -high-cpu, which would scale the warm node's score down. These
        # checks are about bytes; load scaling has unit tests.
        agent = server.succeed("cat /etc/k3snix/agent.yaml")
        assert "- -peer-port=9860\n" in agent, "agent args changed"
        apply(agent.replace("http://k3snix-origin.k3snix.svc.cluster.local:9877", f"http://{origin_ip}:9877")
              .replace("- -peer-port=9860\n", "- -peer-port=9860\n            - -load-interval=0\n"))
        # Held-share scoring (-scale-bytes=0), as deploy/ ships it: the pinned
        # closures are far below the flag's default byte scale, which would
        # score every node about 10.
        extender = server.succeed("cat /etc/k3snix/extender.yaml")
        assert "- -scale-bytes=0\n" in extender, "extender no longer runs held-share scoring"
        apply(extender.replace("image: k3snix:dev", "image: k3snix:nix"))
        apply(re.sub(r"image: registry.k8s.io/kube-scheduler:\S+", "image: registry.k8s.io/kube-scheduler:v1.36.4",
                     server.succeed("cat /etc/k3snix/scheduler.yaml")))
        lr = server.succeed("cat /etc/k3snix/lrscheduler.yaml")
        assert "value: REGISTRY" in lr, "lrscheduler manifest changed"
        apply(lr.replace("value: REGISTRY", f"value: {ips['server']}:5000"))
        for what in ["-n kube-system deployment/coredns", "-n k3snix ds/k3snix-agent",
                     "-n k3snix deployment/k3snix-extender", "-n k3snix deployment/k3snix-scheduler",
                     "-n k3snix deployment/lrscheduler"]:
            server.wait_until_succeeds(f"kubectl rollout status {what} --timeout=10s", timeout=600)
        server.wait_until_succeeds("kubectl get serviceaccount default")

    pod_yaml = server.succeed("cat /etc/k3snix/pod.yaml")

    def run_pod(name, root, command, scheduler, node=None):
        apply(hoststore_pod(pod_yaml, name, root, command, scheduler, node))

    def pod_node(name):
        return kubectl(f"get pod {name} -o jsonpath='{{.spec.nodeName}}'").strip()

    def init_reply(name):
        return json.loads(kubectl(f"logs {name} -c k3snix-fetch"))

    def trace(pod):
        for line in reversed(kubectl("-n k3snix logs deployment/k3snix-extender").splitlines()):
            if f'"pod":"default/{pod}"' in line:
                return json.loads(line.split("prioritize ", 1)[1])
        return None

    def bare_pod(name, root):
        # A k3snix pod that only gets placed: no init fetch, no store mount.
        return ("apiVersion: v1\nkind: Pod\nmetadata:\n"
                f"  name: {name}\n  annotations:\n    k3snix.io/root: {root}\n"
                "spec:\n  schedulerName: k3snix\n  restartPolicy: Never\n  containers:\n"
                "    - name: c\n      image: k3snix:nix\n      imagePullPolicy: Never\n"
                '      command: ["/bin/bash", "-c", "true"]\n')

    def wait_phase(pod, phase="Succeeded"):
        server.wait_until_succeeds(
            f"kubectl get pod {pod} -o jsonpath='{{.status.phase}}' | grep -x {phase}", timeout=300)

    with subtest("the k3snix scheduler reaches the extender"):
        # The extender is ignorable: until the scheduler reaches its Service,
        # k3snix pods are placed without it. Wait for a scored canary.
        for _ in range(30):
            server.succeed("kubectl delete pod canary --ignore-not-found --wait=true")
            apply(bare_pod("canary", canary_root))
            try:
                server.wait_until_succeeds("kubectl get pod canary -o jsonpath='{.spec.nodeName}' | grep .", timeout=60)
            except Exception:
                print(server.execute("kubectl describe pod canary; kubectl -n k3snix logs deployment/k3snix-scheduler --tail=60;"
                                     " kubectl -n k3snix logs deployment/k3snix-extender --tail=20")[1])
                raise
            if trace("canary") is not None:
                break
            server.sleep(5)
        else:
            raise Exception("the extender never scored a pod")
        kubectl("delete pod canary --wait=false")

    warm = "worker1"
    with subtest("a worker warmed from the origin"):
        r = json.loads(workers[warm].succeed(
            "curl -sSf -X POST http://127.0.0.1:9860/v1/fetch -d '{\"label\":\"share-a\"}'"))
        print(json.dumps({k: v for k, v in r.items() if k != "fetched"}))
        assert r["fetched_bytes"] > 0 and r["origin_bytes"] == r["fetched_bytes"] and r["peer_bytes"] == 0, r

    with subtest("an agent serves the catalog's paths and no other store path (#96)"):
        system = workers[warm].succeed("readlink -f /run/current-system").strip()
        for path, want in [(hello_root, "200"), (system, "404")]:
            got = workers[warm].succeed("curl -s -o /dev/null -w '%{http_code}' "
                                        f"http://127.0.0.1:9860/{path.split('/')[3][:32]}.narinfo")
            assert got == want, (path, got)

    with subtest("k3snix arm: a closure only one worker holds is placed there"):
        r = json.loads(workers[warm].succeed(
            "curl -sSf -X POST http://127.0.0.1:9860/v1/fetch -d '{\"label\":\"unrelated-b\"}'"))
        assert r["fetched_bytes"] > 0, r
        apply(bare_pod("placed", placed_root))
        wait_phase("placed")
        t = trace("placed")
        print(json.dumps(t))
        scores = {n["node"]: n["score"] for n in t["nodes"]}
        assert scores == {w: (10 if w == warm else 0) for w in workers}, scores
        assert pod_node("placed") == warm, (pod_node("placed"), scores)

    with subtest("gate 9: cache attraction never overrides a filter"):
        kubectl(f"taint node {warm} k3snix.io/gate=9:NoSchedule")
        apply(bare_pod("filtered", placed_root))
        wait_phase("filtered")
        assert pod_node("filtered") != warm, pod_node("filtered")
        kubectl(f"taint node {warm} k3snix.io/gate-")

    with subtest("gate 9: a burst does not pile onto the warm node"):
        # Past the extender's -recent-window (10 s) from "placed", so the
        # burst starts with the warm node attracting.
        server.sleep(11)
        burst = [f"burst-{i}" for i in range(6)]
        apply("\n---\n".join(bare_pod(p, placed_root) for p in burst))
        for p in burst:
            wait_phase(p)
        on = [pod_node(p) for p in burst]
        for p in burst:
            print(p, pod_node(p), json.dumps([(n["node"], n["score"], n.get("recent", False)) for n in trace(p)["nodes"]]))
        # The extender's part: after the first replica the warm node is
        # damped and outscores no one. Ties are then the default plugins'
        # (in a run they put 3 of 6 on it), so no exact count is asserted.
        for p in burst[1:]:
            by_node = {n["node"]: n for n in trace(p)["nodes"]}
            assert by_node[warm].get("recent") and \
                by_node[warm]["score"] == min(n["score"] for n in by_node.values()), (p, by_node)
        assert on.count(warm) < len(burst), on

    # Every node holds nearly all of hello, so the scores barely differ and
    # this is no placement test (unrelated-b above is): it checks the
    # extender sees what each worker is missing.
    with subtest("k3snix arm: the extender sees what each worker is missing"):
        run_pod("hello-k3snix", hello_root, ["$(ROOT)/bin/hello"], "k3snix")
        wait_phase("hello-k3snix")
        assert kubectl("logs hello-k3snix -c app").strip() == "Hello, world!"
        t = trace("hello-k3snix")
        print(json.dumps(t))
        by_node = {n["node"]: n for n in t["nodes"]}
        assert set(by_node) == set(workers), by_node
        assert by_node[warm]["missing_bytes"] == 0, by_node
        for w in workers:
            if w != warm:
                assert by_node[w]["missing_bytes"] > 0, by_node
        top = max(n["score"] for n in t["nodes"])
        assert by_node[warm]["score"] == top, by_node
        placed = pod_node("hello-k3snix")
        assert by_node[placed]["score"] == top, (placed, by_node)
        if [n["score"] for n in t["nodes"]].count(top) == 1:
            assert placed == warm, (placed, by_node)
        r = init_reply("hello-k3snix")
        assert r["fetched_bytes"] == r["predicted_bytes"] == by_node[placed]["missing_bytes"], (r, by_node)

    cold = next(w for w in workers if w not in (warm, pod_node("hello-k3snix")))
    with subtest("default-hoststore arm: a cold worker fetches from its peer first"):
        # Peers are tried in a random order (#100), so any worker that holds
        # hello (warm, and hello-k3snix's node) may serve it.
        served = {w: metric(w, "k3snix_nar_bytes_served") for w in workers if w != cold}
        run_pod("hello-default", hello_root, ["$(ROOT)/bin/hello"], "default-scheduler", node=cold)
        wait_phase("hello-default")
        assert kubectl("logs hello-default -c app").strip() == "Hello, world!"
        r = init_reply("hello-default")
        print(json.dumps({k: v for k, v in r.items() if k != "fetched"}))
        assert r["fetched_bytes"] > 0 and r["peer_bytes"] == r["fetched_bytes"] and r["origin_bytes"] == 0, r
        assert metric(cold, "k3snix_fetch_peer_bytes") == r["peer_bytes"]
        assert sum(metric(w, "k3snix_nar_bytes_served") - n for w, n in served.items()) >= r["peer_bytes"], served
        # Gate 5: the store diff shows the whole closure, valid.
        paths = " ".join(p["path"] for p in manifests["share-a"]["paths"])
        workers[cold].succeed(f"nix-store --verify-path {paths}")

    with subtest("coreutils runs under both arms from a read-only store"):
        run_pod("tools-k3snix", tools_root, ["$(ROOT)/bin/sleep", "3600"], "k3snix")
        run_pod("tools-default", tools_root, ["$(ROOT)/bin/sleep", "3600"], "default-scheduler", node=cold)
        for p in ["tools-k3snix", "tools-default"]:
            server.wait_until_succeeds(f"kubectl wait --for=condition=Ready pod/{p} --timeout=10s", timeout=300)
            err = server.fail(f"kubectl exec {p} -c app -- {tools_root}/bin/touch /nix/store/k3snix-write-test 2>&1")
            assert "Read-only file system" in err, err

    with subtest("deleted pods drop their roots, and GC then removes hello"):
        hello_nodes = {pod_node("hello-k3snix"), cold}
        tools_nodes = [pod_node("tools-k3snix"), cold]
        # One root per host-store pod, on whichever worker it runs.
        placed = [pod_node(p) for p in ["hello-k3snix", "hello-default", "tools-k3snix", "tools-default"]]
        for w in workers:
            assert metric(w, "k3snix_gc_roots") == placed.count(w), (w, placed)
        for w in hello_nodes:
            workers[w].succeed(f"nix-collect-garbage && nix-store --verify-path {hello_root}")
        kubectl("delete pod hello-k3snix hello-default --wait=true")
        for w in hello_nodes:
            want = tools_nodes.count(w)
            workers[w].wait_until_succeeds(f"test $(ls {roots} | wc -l) = {want}", timeout=120)
            assert metric(w, "k3snix_gc_roots") == want
        for w in workers.values():
            w.succeed("nix-collect-garbage")
            w.fail(f"test -e {hello_root}")

    registry = f"{ips['server']}:5000"
    with subtest("the registry holds every closure's fine and coarse image"):
        server.wait_for_unit("k3snix-registry-push.service")
        repos = json.loads(server.succeed(f"curl -sSf http://{registry}/v2/_catalog"))["repositories"]
        assert sorted(repos) == sorted(f"k3snix-oci/{l}" for l in manifests), repos
        accept = "application/vnd.docker.distribution.manifest.v2+json"
        for label, m in manifests.items():
            for g, want in [("fine", len(m["paths"]) + 1), ("coarse", 2)]:
                got = json.loads(server.succeed(
                    f"curl -sSf -H 'Accept: {accept}' http://{registry}/v2/k3snix-oci/{label}/manifests/{g}"))
                # One layer per store path, or all in one, plus the
                # customisation layer.
                assert len(got["layers"]) == want, (label, g, len(got["layers"]), want)

    with subtest("k3snix-shape holds the server's private link to the limit (#65)"):
        # The largest layer of any image: one blob, downloaded by a worker
        # from the registry on the server, whose egress is shaped.
        accept = "application/vnd.docker.distribution.manifest.v2+json"
        size, digest, label = max(
            (layer["size"], layer["digest"], l)
            for l in manifests
            for layer in json.loads(server.succeed(
                f"curl -sSf -H 'Accept: {accept}' http://{registry}/v2/k3snix-oci/{l}/manifests/coarse"))["layers"])
        url = f"http://{registry}/v2/k3snix-oci/{label}/blobs/{digest}"

        def mbps():
            return float(workers["worker1"].succeed(f"curl -sSf -o /dev/null -w '%{{speed_download}}' {url}")) * 8 / 1e6

        limit = 20
        server.succeed(f"k3snix-shape {limit}")
        assert server.succeed("k3snix-shape show").strip() == str(limit)
        shaped = mbps()
        server.succeed("k3snix-shape off")
        assert server.succeed("k3snix-shape show").strip() == "off"
        unshaped = mbps()
        print(f"{size} bytes: {shaped:.1f} Mbit/s shaped at {limit}, {unshaped:.1f} unshaped")
        assert shaped <= limit * 1.1, shaped
        assert unshaped > limit * 1.5, unshaped

    with subtest(f"a worker pulls both granularities over HTTP on {runtime} and runs them"):
        for g in ["fine", "coarse"]:
            apply("apiVersion: v1\nkind: Pod\nmetadata:\n"
                  f"  name: oci-{g}\nspec:\n  restartPolicy: Never\n"
                  f"  nodeSelector:\n    kubernetes.io/hostname: {cold}\n  containers:\n"
                  f"    - name: app\n      image: {registry}/k3snix-oci/share-a:{g}\n"
                  f'      command: ["{hello_root}/bin/hello"]\n')
            wait_phase(f"oci-{g}")
            assert kubectl(f"logs oci-{g}").strip() == "Hello, world!"

    roots_of = {l: m["root"] for l, m in manifests.items()}

    def snapshot(w):
        s = json.loads(workers[w].succeed("k3snix-store-state snapshot"))
        assert s["node"] == w and s["runtime"] == runtime, s
        return {l for l, r in roots_of.items() if r in s["store_paths"]}, s["images"]

    def reset_all():
        kubectl("delete pod --all --wait=true")
        for m in [server, *workers.values()]:
            m.succeed("k3snix-store-state reset")
        # A restarted agent forgets the paths it held, and its NAR cache.
        kubectl("-n k3snix rollout restart ds/k3snix-agent")
        server.wait_until_succeeds("kubectl -n k3snix rollout status ds/k3snix-agent --timeout=10s", timeout=300)
        for w in workers:
            assert snapshot(w) == (set(), []), (w, snapshot(w))
            # No unnamed image keeps a baseline image's layers.
            if runtime == "docker":
                assert workers[w].succeed("docker images -q --filter dangling=true").strip() == "", w

    with subtest("store state: reset makes every worker cold and refills the registry"):
        accept = "application/vnd.docker.distribution.manifest.v2+json"
        url = f"http://{registry}/v2/k3snix-oci/share-a/manifests/fine"
        digest = server.succeed(
            f"curl -sSfI -H 'Accept: {accept}' {url} | tr -d '\\r' | sed -n 's/^docker-content-digest: //Ip'").strip()
        server.succeed(f"curl -sSf -X DELETE http://{registry}/v2/k3snix-oci/share-a/manifests/{digest}")
        server.fail(f"curl -sSf -H 'Accept: {accept}' {url}")
        print(workers[cold].succeed("k3snix-store-state snapshot"))
        assert snapshot(cold)[1], "the oci pods should have left images on the cold worker"
        reset_all()
        server.succeed(f"curl -sSf -H 'Accept: {accept}' {url}")

    with subtest("store state: seeding a closure and an image"):
        print(workers["worker2"].succeed(f"k3snix-store-state seed-closure {placed_root}"))
        workers["worker3"].succeed("k3snix-store-state seed-image share-a fine")
        assert snapshot("worker1") == (set(), [])
        assert snapshot("worker2") == ({"unrelated-b"}, []), snapshot("worker2")
        assert snapshot("worker3") == (set(), [f"{registry}/k3snix-oci/share-a:fine"]), snapshot("worker3")

    with subtest("store state: skew is what a real deploy leaves behind"):
        reset_all()
        run_pod("skew-v1", canary_root, ["/bin/bash", "-c", "true"], "k3snix")
        wait_phase("skew-v1")
        node = pod_node("skew-v1")
        kubectl("delete pod skew-v1 --wait=true")
        workers[node].wait_until_succeeds(f"test -z \"$(ls {roots})\"", timeout=120)
        for w in workers:
            assert snapshot(w) == ({"unrelated-a"} if w == node else set(), []), (w, snapshot(w))
        reset_all()

    with subtest("harness: churn once on every arm"):
        run_harness(server, workers, runtime, registry, manifests)
        reset_all()

    # Last: the extender stays down.
    with subtest("gate 8: with the extender gone, k3snix pods still schedule"):
        kubectl("-n k3snix scale deployment/k3snix-extender --replicas=0")
        server.wait_until_succeeds("test -z \"$(kubectl -n k3snix get pods -l app=k3snix-extender -o name)\"", timeout=120)
        apply(bare_pod("no-extender", placed_root))
        wait_phase("no-extender")
  '';
}
