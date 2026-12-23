# Evaluates the node configurations of sample cluster files, one per
# provider and a few arms and runtimes, and checks what each provider must
# get right before anything is installed on a real machine (#62). Only
# evaluation is forced, as in node-variants.nix.
{
  pkgs,
  clusterNodes,
}:
let
  lib = pkgs.lib;

  sample = provider: arm: runtime: {
    name = "${provider}-test";
    inherit provider arm runtime;
    workloads = "bench";
    ssh_keys = [ "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyForTheCheck test" ];
    nodes =
      lib.imap0
        (i: name: {
          inherit name;
          worker = i > 0;
          private_ip =
            if provider == "netcup" then "10.70.0.${toString (i + 1)}" else "10.128.0.${toString (i + 2)}";
          public_ip = "203.0.113.${toString (i + 10)}";
          wg_public_key = if provider == "netcup" then "key${toString i}=" else null;
        })
        [
          "server"
          "w1"
          "w2"
          "w3"
        ];
  };

  clusters = [
    (sample "gcp" "k3snix" "containerd")
    (sample "gcp" "vanilla" "docker")
    (sample "netcup" "lrscheduler-p2p" "containerd")
    (sample "netcup" "default-hoststore" "docker")
  ];

  check =
    cluster:
    lib.concatStrings (
      lib.mapAttrsToList (
        name: sys:
        let
          c = sys.config;
          n = lib.findFirst (x: x.name == name) null cluster.nodes;
          server = lib.head cluster.nodes;
          netcup = cluster.provider == "netcup";
          exec = toString c.systemd.services.k3s.serviceConfig.ExecStart;
          fw = c.networking.firewall;
          iface = if netcup then "wg0" else "eth0";
          expect = cond: msg: if cond then true else throw "${cluster.name}/${name}: ${msg}";
          ok = lib.all (x: x) [
            (expect (c.networking.hostName == name) "hostname is not the node name")
            (expect (c.k3snix.node.workloads == cluster.workloads) "registry images are not the cluster file's workloads")
            (expect (c.k3snix.node.privateInterface == iface) "private interface is not ${iface}")
            (expect (lib.hasInfix "--node-ip=${n.private_ip}" exec) "node IP is not the private address")
            (expect (lib.hasInfix "--flannel-iface=${iface}" exec) "flannel is not on ${iface}")
            (expect (
              n.worker -> lib.hasInfix "https://${server.private_ip}:6443" exec
            ) "agent does not join the server's private address")
            (expect (
              lib.hasInfix "node-role.kubernetes.io/control-plane=true:NoSchedule" exec == !n.worker
            ) "control-plane taint on the wrong nodes")
            (expect (
              c.disko.devices.disk.main.device == (if netcup then "/dev/vda" else "/dev/sda")
            ) "wrong install disk")
            (expect (c.k3snix.node.tokenFile == "/var/lib/k3snix/token") "token is not read from /var/lib")
            (expect (c.users.users.root.openssh.authorizedKeys.keys == cluster.ssh_keys) "root SSH keys")
            (expect (c.networking.wireguard.interfaces ? wg0 == netcup) "WireGuard only on netcup")
            (expect (
              !netcup || lib.length c.networking.wireguard.interfaces.wg0.peers == 3
            ) "WireGuard peers are not the other three nodes")
            (expect (
              lib.hasInfix "-A FORWARD -i eth0 -m conntrack --ctstate NEW -j DROP" fw.extraCommands == netcup
            ) "pods' hostPorts are open publicly on netcup, or blocked on GCP")
            (expect (lib.elem 51820 fw.allowedUDPPorts == netcup) "WireGuard port on the wrong provider")
            (expect (lib.elem 5201 fw.interfaces.${iface}.allowedTCPPorts) "iperf3 not open privately")
            (expect (!lib.elem 5201 fw.allowedTCPPorts) "iperf3 open publicly")
          ];
          drv = builtins.unsafeDiscardStringContext c.system.build.toplevel.drvPath;
        in
        assert ok;
        "${cluster.name}/${name} ${drv}\n"
      ) (clusterNodes cluster)
    );
in
pkgs.writeText "k3snix-cluster-nodes" (lib.concatMapStrings check clusters)
