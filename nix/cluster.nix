# The NixOS configurations of one real cluster (#62), from its cluster file
# (hack/provision.py; the same file hack/harness.py reads): one per node,
# named as the node, every node the same arm and runtime. The first node
# that is not a worker is the K3s server, and it serves the registry.
{
  nixpkgs,
  modules,
}:
cluster:
let
  lib = nixpkgs.lib;
  servers = lib.filter (n: !n.worker) cluster.nodes;
  server = lib.head servers;
  netcup = cluster.provider == "netcup";
in
assert lib.assertMsg (
  lib.length servers == 1
) "cluster ${cluster.name}: exactly one node must have worker = false";
lib.listToAttrs (
  map (n: {
    inherit (n) name;
    value = lib.nixosSystem {
      system = "x86_64-linux";
      modules = modules ++ [
        {
          # The Kubernetes node name, which the harness checks.
          networking.hostName = n.name;
          k3snix.cluster = {
            inherit (cluster) provider;
            sshKeys = cluster.ssh_keys;
            wireguard = lib.mkIf netcup {
              address = n.private_ip;
              peers = map (p: {
                publicKey = p.wg_public_key;
                endpoint = "${p.public_ip}:51820";
                address = p.private_ip;
              }) (lib.filter (p: p.name != n.name) cluster.nodes);
            };
          };
          k3snix.node = {
            enable = true;
            inherit (cluster) arm runtime workloads;
            role = if n.worker then "agent" else "server";
            nodeIP = n.private_ip;
            serverAddr = lib.optionalString n.worker "https://${server.private_ip}:6443";
            registry = "${server.private_ip}:5000";
            serveRegistry = !n.worker;
          };
          # Workloads run on the workers only, as in the VM tests.
          services.k3s.extraFlags = lib.optionals (!n.worker) [
            "--node-taint node-role.kubernetes.io/control-plane=true:NoSchedule"
          ];
        }
      ];
    };
  }) cluster.nodes
)
