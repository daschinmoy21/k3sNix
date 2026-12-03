# A benchmark node must not evict or delete images when its disk fills: the
# harness resets stores between runs, and an image deleted mid-run would be
# pulled again inside the timing. K3s's defaults evict at 5% free, so this
# fills the root disk to about 98% and checks that the kubelet never reports
# DiskPressure or tries to reclaim space.
{ pkgs, nodeModule }:
pkgs.testers.runNixOSTest {
  name = "k3snix-node-eviction";
  nodes.node =
    { config, ... }:
    {
      imports = [ nodeModule ];
      virtualisation.memorySize = 2048;
      virtualisation.diskSize = 4096;
      k3snix.node = {
        enable = true;
        arm = "vanilla";
        role = "server";
        privateInterface = "eth1";
        nodeIP = config.networking.primaryIPAddress;
        tokenFile = pkgs.writeText "k3s-token" "k3snix-test-token";
      };
      services.k3s.extraFlags = [ "--disable coredns,local-storage,metrics-server" ];
    };
  testScript = ''
    condition = "k3s kubectl get node node -o jsonpath='{.status.conditions[?(@.type==\"%s\")].status}'"
    node.wait_for_unit("k3s")
    node.wait_until_succeeds((condition % "Ready") + " | grep -x True", timeout=180)

    with subtest("a 98% full disk raises no DiskPressure and reclaims nothing"):
        node.succeed(
            "free=$(df --output=avail -B1 / | tail -1); size=$(df --output=size -B1 / | tail -1); "
            "fallocate -l $(( free - size / 50 )) /fill"
        )
        # The eviction manager checks every 10 s; K3s's defaults report
        # DiskPressure within one or two checks at this fill level.
        node.sleep(45)
        pressure = node.succeed(condition % "DiskPressure").strip()
        assert pressure == "False", f"DiskPressure is {pressure!r}"
        node.fail("journalctl -u k3s | grep -i 'eviction manager: attempting to reclaim'")
  '';
}
