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
  ...
}:
let
  cfg = config.k3snix.cluster;
  netcup = cfg.provider == "netcup";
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
    networking.useDHCP = true;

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
    # The firewall's port lists cover the host's own sockets only. A hostPort
    # (the agent's 9860) or NodePort is forwarded to a pod instead, so without
    # this it is open to the internet. In mangle, which runs before K3s's own
    # FORWARD rules. GCP needs none: its VPC firewall drops these ports.
    networking.firewall.extraCommands = lib.mkIf netcup ''
      ip46tables -t mangle -D FORWARD -i eth0 -m conntrack --ctstate NEW -j DROP 2>/dev/null || true
      ip46tables -t mangle -A FORWARD -i eth0 -m conntrack --ctstate NEW -j DROP
    '';

    # hack/provision.py measure: ping and iperf3 between nodes, on the
    # private network only.
    environment.systemPackages = [ pkgs.iperf3 ];
    networking.firewall.interfaces.${config.k3snix.node.privateInterface}.allowedTCPPorts = [ 5201 ];

    # The machines are reinstalled, never upgraded in place.
    system.stateVersion = lib.trivial.release;
  };
}
