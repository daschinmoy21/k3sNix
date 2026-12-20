# B3 on a local VM cluster (#88): one K3s server and two workers with the
# lrscheduler-p2p arm, so K3s's embedded registry mirror (Spegel) shares
# image layers between nodes. Checks that
#   - with the registry stopped, a worker still pulls an image another
#     worker holds: the layers came from the peer
#   - hack/harness.py runs churn on B3, coarse and fine
# The mirror is on for the whole cluster, so B3 cannot share a cluster with
# the other arms (docs/evaluation.md).
#
#   nix build .#tests.p2p -L
{
  pkgs,
  k3snix,
  imageLrscheduler,
  closures,
  nodeModule,
}:
let
  lib = pkgs.lib;
  common = import ./common.nix { inherit pkgs k3snix closures; };
  airgap = pkgs.k3s.passthru.airgap-images-amd64-tar-zst;
  token = pkgs.writeText "k3s-token" "k3snix-test-token";

  k3sNode =
    role:
    { config, nodes, ... }:
    {
      imports = [ nodeModule ];
      k3snix.node = {
        enable = true;
        arm = "lrscheduler-p2p";
        runtime = "containerd";
        inherit role;
        tokenFile = token;
        privateInterface = "eth1";
        nodeIP = config.networking.primaryIPAddress;
        serverAddr = lib.optionalString (
          role == "agent"
        ) "https://${nodes.server.networking.primaryIPAddress}:6443";
        registry = "${nodes.server.networking.primaryIPAddress}:5000";
        serveRegistry = role == "server";
      };
      services.k3s.extraFlags = lib.optionals (role == "server") [
        "--disable local-storage,metrics-server"
        "--node-taint node-role.kubernetes.io/control-plane=true:NoSchedule"
      ];
      services.k3s.images = [
        airgap
        imageLrscheduler
      ];
      virtualisation.useNixStoreImage = true;
      virtualisation.writableStore = true;
      virtualisation.diskSize = 8192;
      virtualisation.memorySize = if role == "server" then 2048 else 1536;
      virtualisation.cores = 2;
      environment.systemPackages = [
        pkgs.bc
        pkgs.curl
        pkgs.jq
      ];
    };
in
pkgs.testers.runNixOSTest {
  name = "k3snix-p2p";

  nodes = {
    server = {
      imports = [ (k3sNode "server") ];
      environment.etc."k3snix/namespace.yaml".source = ../../deploy/00-namespace.yaml;
      environment.etc."k3snix/lrscheduler.yaml".source = ../../deploy/32-lrscheduler.yaml;
    };
    worker1 = k3sNode "agent";
    worker2 = k3sNode "agent";
  };

  testScript =
    { nodes, ... }:
    ''
      import json
      ${common.harnessHelpers}

      registry = "${nodes.server.networking.primaryIPAddress}:5000"
      workers = {m.name: m for m in [worker1, worker2]}

      start_all()
      server.wait_for_unit("k3s.service")
      server.wait_until_succeeds(
          "test $(kubectl get nodes --no-headers | grep -cw Ready) = 3", timeout=600)
      server.succeed("kubectl apply -f /etc/k3snix/namespace.yaml")
      lr = server.succeed("cat /etc/k3snix/lrscheduler.yaml")
      assert "value: REGISTRY" in lr, "lrscheduler manifest changed"
      lr = lr.replace("value: REGISTRY", f"value: {registry}")
      server.succeed(f"kubectl apply -f - <<'EOF'\n{lr}\nEOF")
      server.wait_until_succeeds("kubectl -n k3snix rollout status deployment/lrscheduler --timeout=10s", timeout=600)
      server.wait_for_unit("k3snix-registry-push.service")

      with subtest("with the registry stopped, a worker pulls the layers from its peer"):
          ref = f"{registry}/k3snix-oci/share-a:fine"
          worker1.succeed(f"k3s crictl pull {ref}")
          # By digest: the peer serves content, whatever the tag points at.
          digest = json.loads(worker1.succeed(f"k3s crictl inspecti -o json {ref}"))["status"]["repoDigests"][0]
          worker2.fail(f"k3s crictl inspecti {digest}")
          server.succeed("systemctl stop docker-registry.service")
          worker2.fail(f"curl -sf --max-time 5 http://{registry}/v2/")
          # Spegel advertises what a node holds on an interval.
          worker2.wait_until_succeeds(f"k3s crictl pull {digest}", timeout=180)
          server.succeed("systemctl start docker-registry.service k3snix-registry-push.service")
          for w in workers.values():
              w.succeed("k3snix-store-state reset")

      with subtest("a reset node's stale advertisement costs a pull little"):
          # Both workers just removed share-a, but Spegel's records of it can
          # outlive that, so a pull may ask a peer first. Compare it with an
          # image no node ever held.
          def pull_s(label):
              t = worker2.succeed(
                  f"s=$(date +%s.%N); k3s crictl pull {registry}/k3snix-oci/{label}:fine >/dev/null;"
                  " echo $(date +%s.%N) - $s | bc")
              return float(t)
          stale, fresh = pull_s("share-a"), pull_s("unrelated-a")
          print(f"pull after reset: {stale:.2f} s; never held: {fresh:.2f} s")
          assert stale < fresh + 2, (stale, fresh)
          for w in workers.values():
              w.succeed("k3snix-store-state reset")

      with subtest("harness: churn on B3, coarse and fine"):
          run_harness(server, workers, "containerd", registry, {})
    '';
}
