# Host-store pods on a K3s node built from nixosModules.node (#53), once per
# runtime: K3s's containerd, and Docker through cri-dockerd (--docker).
#
#   origin: holds the pinned closures and serves them, -catalog-only.
#   node:   a single-node K3s server, arm k3snix. The agent runs from
#           deploy/nix-node/10-agent-daemonset.yaml, and the pods from
#           deploy/examples/hello-hoststore.yaml with the host's /nix/store.
#
# Checks, the same on both runtimes: hello and coreutils pods run from store
# paths the init container fetched, a pod cannot write to the store, each pod
# holds a GC root that keeps its closure through nix-collect-garbage, and a
# deleted pod's root is removed so its paths can be collected.
#
# Placement is not tested here (one node, default scheduler); the k3d smoke
# covers the extender.
#
#   nix build .#tests.hoststore-docker -L
#   nix build .#tests.hoststore-containerd -L
{
  pkgs,
  k3snix,
  imageNix,
  closures,
  nodeModule,
  runtime,
}:
let
  # A tarball, so the image's contents load into the runtime, not the store.
  pauseImage = pkgs.dockerTools.buildImage {
    name = "test.local/pause";
    tag = "local";
    copyToRoot = [ pkgs.pkgsStatic.busybox ];
    config.Entrypoint = [
      "/bin/sleep"
      "inf"
    ];
  };
in
pkgs.testers.runNixOSTest {
  name = "k3snix-hoststore-${runtime}";

  nodes = {
    origin = {
      virtualisation.useNixStoreImage = true;
      virtualisation.writableStore = true;
      networking.firewall.allowedTCPPorts = [ 9877 ];
      environment.etc."k3snix-catalog".source = "${closures}/manifests";
      systemd.services.k3snix-origin = {
        wantedBy = [ "multi-user.target" ];
        path = [ pkgs.nix ];
        serviceConfig.ExecStart = "${k3snix}/bin/k3snix-agent -listen=:9877 -store=/nix/store -catalog=${closures}/manifests -catalog-only";
      };
    };

    node =
      { config, ... }:
      {
        imports = [ nodeModule ];
        k3snix.node = {
          enable = true;
          arm = "k3snix";
          inherit runtime;
          role = "server";
          tokenFile = pkgs.writeText "k3s-token" "k3snix-test-token";
          privateInterface = "eth1";
          nodeIP = config.networking.primaryIPAddress;
        };
        # No cluster DNS or add-ons: the pods reach the agent on the node IP
        # and the agent reaches the origin by address.
        services.k3s.extraFlags = [
          "--disable coredns,local-storage,metrics-server"
          "--pause-image test.local/pause:local"
        ];
        virtualisation.useNixStoreImage = true;
        virtualisation.writableStore = true;
        virtualisation.diskSize = 8192;
        virtualisation.memorySize = 3072;
        virtualisation.cores = 2;
        environment.systemPackages = [
          pkgs.jq
          pkgs.gzip
        ];
        environment.etc."k3snix-image.tar.gz".source = imageNix;
        environment.etc."pause-image.tar.gz".source = pauseImage;
        environment.etc."k3snix-agent.yaml".source = ../../deploy/nix-node/10-agent-daemonset.yaml;
        environment.etc."k3snix-namespace.yaml".source = ../../deploy/00-namespace.yaml;
        environment.etc."k3snix-pod.yaml".source = ../../deploy/examples/hello-hoststore.yaml;
      };
  };

  testScript = ''
    import json, re

    runtime = "${runtime}"
    roots = "/nix/var/nix/gcroots/k3snix"

    start_all()
    origin.wait_for_open_port(9877)
    node.wait_for_unit("k3s.service")
    node.wait_until_succeeds("kubectl get node node -o name")

    # Copied as text: naming the manifests in this script would put every
    # path they reference into the node's store (see agent-nix.nix).
    node.succeed("mkdir -p /catalog")
    manifests = {}
    for name in origin.succeed("ls /etc/k3snix-catalog").split():
        data = origin.succeed(f"cat /etc/k3snix-catalog/{name}")
        node.succeed(f"cat > /catalog/{name} <<'EOF'\n{data}\nEOF")
        manifests[name.removesuffix(".json")] = json.loads(data)
    hello_root = manifests["share-a"]["root"]
    tools_root = manifests["share-b"]["root"]
    node.fail(f"test -e {hello_root}")

    with subtest(f"images load into {runtime}"):
        for img in ["k3snix-image", "pause-image"]:
            if runtime == "docker":
                node.succeed(f"docker load -i /etc/{img}.tar.gz")
            else:
                node.wait_until_succeeds("k3s ctr version")
                node.succeed(f"zcat /etc/{img}.tar.gz | k3s ctr image import -")
        label = node.succeed("kubectl get node node -o jsonpath='{.metadata.labels.k3snix\\.io/runtime}'")
        assert label == runtime, label
        cri = node.succeed("kubectl get node node -o jsonpath='{.status.nodeInfo.containerRuntimeVersion}'")
        assert cri.startswith(runtime), cri

    with subtest("the agent DaemonSet runs on the node"):
        origin_ip = origin.succeed("ip -4 -o addr show eth1").split()[3].split("/")[0]
        agent = node.succeed("cat /etc/k3snix-agent.yaml")
        agent = agent.replace("http://k3snix-origin.k3snix.svc.cluster.local:9877", f"http://{origin_ip}:9877")
        # One node: no peers, and no cluster DNS to resolve them.
        agent = re.sub(r"\n *- -peers-dns=.*", "", agent)
        node.succeed(f"cat > /root/agent.yaml <<'EOF'\n{agent}\nEOF")
        node.succeed("kubectl apply -f /etc/k3snix-namespace.yaml")
        node.wait_until_succeeds("kubectl -n k3snix get serviceaccount default")
        node.succeed("kubectl -n k3snix create configmap k3snix-catalog --from-file=/catalog")
        node.succeed("kubectl apply -f /root/agent.yaml")
        node.wait_until_succeeds("kubectl -n k3snix rollout status ds/k3snix-agent --timeout=10s", timeout=300)
        node.wait_until_succeeds("kubectl get serviceaccount default")

    pod_yaml = node.succeed("cat /etc/k3snix-pod.yaml")

    def run_pod(name, root, command):
        y = (pod_yaml.replace("name: hoststore-app", f"name: {name}")
             .replace("k3snix.io/root: ROOT", f"k3snix.io/root: {root}")
             .replace('command: ["$(ROOT)/bin/hello"]', f"command: {json.dumps(command)}")
             .replace("schedulerName: k3snix", "schedulerName: default-scheduler")
             .replace("image: k3snix:dev", "image: k3snix:nix")
             .replace("path: /var/lib/k3snix/store", "path: /nix/store"))
        node.succeed(f"kubectl apply -f - <<'EOF'\n{y}\nEOF")

    def init_reply(name):
        return json.loads(node.succeed(f"kubectl logs {name} -c k3snix-fetch"))

    def pod_roots():
        return sorted(node.succeed(f"ls {roots}").split())

    with subtest("hello runs from the fetched store path"):
        run_pod("hello", hello_root, ["$(ROOT)/bin/hello"])
        node.wait_until_succeeds("kubectl get pod hello -o jsonpath='{.status.phase}' | grep -x Succeeded", timeout=300)
        out = node.succeed("kubectl logs hello -c app").strip()
        assert out == "Hello, world!", out
        r = init_reply("hello")
        assert r["fetched_bytes"] > 0 and r["fetched_bytes"] == r["predicted_bytes"], r
        node.succeed(f"nix-store --verify-path {hello_root}")

    # coreutils is in the node's own system closure, so this fetch finds it all local.
    with subtest("coreutils runs, fetching only what the node lacks"):
        run_pod("tools", tools_root, ["$(ROOT)/bin/sleep", "3600"])
        node.wait_until_succeeds("kubectl wait --for=condition=Ready pod/tools --timeout=10s", timeout=300)
        r = init_reply("tools")
        assert r["fetched_bytes"] == r["predicted_bytes"], r
        assert r["local_hits"] > 0, r
        print(f"tools: fetched {r['fetched_bytes']} bytes, {r['local_hits']} paths already local")

    with subtest("a pod cannot write to the host store"):
        err = node.fail(f"kubectl exec tools -c app -- {tools_root}/bin/touch /nix/store/k3snix-write-test 2>&1")
        assert "Read-only file system" in err, err
        node.fail("test -e /nix/store/k3snix-write-test")

    with subtest("each pod's root keeps its closure through garbage collection"):
        uids = sorted(node.succeed(f"kubectl get pod {p} -o jsonpath='{{.metadata.uid}}'") for p in ["hello", "tools"])
        assert pod_roots() == uids, (pod_roots(), uids)
        node.succeed("nix-collect-garbage")
        node.succeed(f"nix-store --verify-path {hello_root}")
        node.succeed(f"nix-store --verify-path {tools_root}")

    with subtest("a deleted pod's root goes, and its paths with the next collection"):
        tools_uid = node.succeed("kubectl get pod tools -o jsonpath='{.metadata.uid}'")
        node.succeed("kubectl delete pod hello --wait=true")
        node.wait_until_succeeds(f"test \"$(ls {roots})\" = {tools_uid}", timeout=120)
        node.succeed("nix-collect-garbage")
        node.fail(f"test -e {hello_root}")
        node.succeed(f"kubectl exec tools -c app -- {tools_root}/bin/true")
        node.succeed(f"nix-store --verify-path {tools_root}")
  '';
}
