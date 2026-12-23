# A benchmark node on a real machine (#62): nix/node.nix plus what a cluster
# adds, for the two providers of docs/evaluation.md (Clusters): the disk
# (disko, so nixos-anywhere can install it), the boot loader, the network,
# SSH, and on netcup the WireGuard network the cluster runs over.
# nix/cluster.nix sets these options from a cluster file written by
# hack/provision.py.
{
  config,
  lib,
  pkgs,
  modulesPath,
  # { k3snix, images, catalogs }, passed by the flake's
  # nixosModules.cluster-node.
  k3snixComponents,
  ...
}:
let
  cfg = config.k3snix.cluster;
  node = config.k3snix.node;
  netcup = cfg.provider == "netcup";
  manifests = "${k3snixComponents.catalogs.${node.workloads}}/manifests";
  peer = lib.types.submodule {
    options = {
      publicKey = lib.mkOption { type = lib.types.str; };
      endpoint = lib.mkOption {
        type = lib.types.str;
        description = "Public host:port.";
      };
      address = lib.mkOption {
        type = lib.types.str;
        description = "Private address on wg0.";
      };
    };
  };
in
{
  imports = [ (modulesPath + "/profiles/qemu-guest.nix") ];

  options.k3snix.cluster = {
    provider = lib.mkOption {
      type = lib.types.enum [
        "gcp"
        "netcup"
      ];
      description = "gcp: n2 VMs on the VPC's internal IPs. netcup: VPS nodes over WireGuard.";
    };
    disk = lib.mkOption {
      type = lib.types.str;
      default = if netcup then "/dev/vda" else "/dev/sda";
      description = "The disk nixos-anywhere wipes and installs to.";
    };
    sshKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      description = "Public keys allowed to log in as root.";
    };
    wireguard = {
      address = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "This node's address on wg0 (netcup).";
      };
      peers = lib.mkOption {
        type = lib.types.listOf peer;
        default = [ ];
        description = "Every other node.";
      };
    };
  };

  config = {
    assertions = [
      {
        assertion = netcup -> cfg.wireguard.address != null;
        message = "k3snix.cluster: a netcup node needs its wireguard.address";
      }
    ];

    # BIOS and UEFI both boot it: GCE and netcup differ, and a wrong guess
    # leaves an unreachable machine.
    disko.devices.disk.main = {
      type = "disk";
      device = cfg.disk;
      content = {
        type = "gpt";
        partitions = {
          bios = {
            size = "1M";
            type = "EF02";
          };
          esp = {
            size = "512M";
            type = "EF00";
            content = {
              type = "filesystem";
              format = "vfat";
              mountpoint = "/boot";
            };
          };
          root = {
            size = "100%";
            content = {
              type = "filesystem";
              format = "ext4";
              mountpoint = "/";
            };
          };
        };
      };
    };
    boot.loader.grub = {
      enable = true;
      efiSupport = true;
      efiInstallAsRemovable = true;
    };
    boot.initrd.availableKernelModules = [
      "virtio_scsi"
      "nvme"
      "sd_mod"
    ];
    boot.kernelParams = [ "console=ttyS0" ];

    # eth0 on both providers, whatever the NIC; addresses from DHCP.
    networking.usePredictableInterfaceNames = false;
    # On eth0 only: on every interface, dhcpcd gives flannel.1 a link-local
    # address whose 169.254.0.0/16 route swallows GCP's DNS server,
    # 169.254.169.254.
    networking.useDHCP = false;
    networking.interfaces.eth0.useDHCP = true;

    services.openssh = {
      enable = true;
      settings.PasswordAuthentication = false;
    };
    users.users.root.openssh.authorizedKeys.keys = cfg.sshKeys;

    k3snix.node = {
      # GCP's VPC is the private network; netcup's is WireGuard over the
      # public addresses.
      privateInterface = if netcup then "wg0" else "eth0";
      # hack/provision.py writes the secrets here; they never enter the store.
      tokenFile = "/var/lib/k3snix/token";
    };

    networking.wireguard.interfaces.wg0 = lib.mkIf netcup {
      ips = [ "${cfg.wireguard.address}/24" ];
      listenPort = 51820;
      privateKeyFile = "/var/lib/k3snix/wg.key";
      peers = map (p: {
        inherit (p) publicKey endpoint;
        allowedIPs = [ "${p.address}/32" ];
        persistentKeepalive = 25;
      }) cfg.wireguard.peers;
    };
    networking.firewall.allowedUDPPorts = lib.optional netcup 51820;

    # hack/provision.py measure: ping and iperf3 between nodes, on the
    # private network only.
    environment.systemPackages = [ pkgs.iperf3 ];
    networking.firewall.interfaces.${node.privateInterface}.allowedTCPPorts = [
      5201
    ]
    ++ lib.optional (node.role == "server") 9877;

    # The images deploy/ runs with imagePullPolicy: Never. K3s imports
    # services.k3s.images into its own containerd only.
    services.k3s.images = lib.mkIf (node.runtime == "containerd") k3snixComponents.images;
    systemd.services.k3snix-images = lib.mkIf (node.runtime == "docker") {
      wantedBy = [ "multi-user.target" ];
      after = [ "docker.service" ];
      requires = [ "docker.service" ];
      serviceConfig.Type = "oneshot";
      serviceConfig.RemainAfterExit = true;
      path = [ pkgs.docker ];
      script = lib.concatMapStrings (i: "docker load -i ${i}\n") k3snixComponents.images;
    };

    # The origin, next to the registry, so host-store and OCI bytes leave
    # the same machine. The catalog references every path it describes, so
    # they are in the server's system closure: a reset keeps them. No agent
    # may run here, or it would serve them as peer bytes (provision.py
    # deploy).
    #
    # It serves gzip, as the registry does (#44), and has every NAR
    # compressed before it counts as started, then keeps them: the registry's
    # layers are compressed beforehand too, and a run must not be slower
    # because the origin sat idle before it.
    systemd.services.k3snix-origin = lib.mkIf (node.role == "server") {
      wantedBy = [ "multi-user.target" ];
      path = [ pkgs.nix ];
      serviceConfig = {
        ExecStart = "${k3snixComponents.k3snix}/bin/k3snix-agent -listen=${node.nodeIP}:9877 -store=/nix/store -catalog=${manifests} -catalog-only -nar-compression=gzip -dump-ttl=87600h";
        ExecStartPost = pkgs.writeShellScript "k3snix-origin-warm" ''
          set -euo pipefail
          ${pkgs.jq}/bin/jq -r '.paths[].path | ltrimstr("/nix/store/")[:32]' ${manifests}/*.json |
            ${pkgs.coreutils}/bin/sort -u |
            ${pkgs.findutils}/bin/xargs -P4 -I{} ${pkgs.curl}/bin/curl -sSf \
              --retry 30 --retry-all-errors --retry-delay 1 -o /dev/null \
              "http://${node.nodeIP}:9877/nar/{}.nar.gz"
        '';
        # Its own /tmp: systemd empties the shared one of files unused for 10
        # days, which the origin would still count as cached, and this one
        # goes when the service stops.
        PrivateTmp = true;
        TimeoutStartSec = "15min";
        # As the registry: it can start before nodeIP is on the interface.
        Restart = "on-failure";
        RestartSec = 2;
      };
    };

    # The machines are reinstalled, never upgraded in place.
    system.stateVersion = lib.trivial.release;
  };
}
