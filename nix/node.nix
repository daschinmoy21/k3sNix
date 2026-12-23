# The one NixOS node configuration every benchmark cluster uses
# (docs/evaluation.md, Clusters). A node is a variant: an arm and a runtime.
# Clusters add only hardware and network settings: the disks, the boot
# loader, and which interface is the private one.
#
# Arms differ mostly at cluster level: the scheduler, the extender and the
# agent DaemonSet are manifests applied by the harness. On the node an arm
# only decides whether the host store is prepared for pods (GC roots for the
# agent), and every node carries its arm and runtime as labels so the
# harness can check what it is measuring.
#
# The k3snix-snapshotter arm is not a variant here. It depends on the #1
# spike; if that succeeds, the arm becomes a variant that also imports
# nixosModules.k3s-with-snapshotter.
{
  config,
  lib,
  pkgs,
  # nix/images.nix of the CI fixtures and of the bench workloads, as
  # { ci, bench }, passed by the flake's nixosModules.node.
  k3snixImages,
  ...
}:
let
  cfg = config.k3snix.node;

  hostStoreArms = [
    "default-hoststore"
    "k3snix"
  ];
  hostStore = lib.elem cfg.arm hostStoreArms;
  # B3: K3s's embedded registry mirror (Spegel) shares layers between nodes.
  # It mirrors the registries in registries.yaml, and is on for the whole
  # cluster once the server enables it.
  p2p = cfg.arm == "lrscheduler-p2p";

  registryPort =
    if cfg.registry == null then null else lib.toInt (lib.last (lib.splitString ":" cfg.registry));

  # Every baseline image, fine and coarse, for every pinned closure, pushed
  # as k3snix-oci/<label>:<granularity>.
  images = lib.concatLists (
    lib.mapAttrsToList (
      granularity: byLabel:
      lib.mapAttrsToList (label: archive: {
        inherit archive;
        ref = "k3snix-oci/${label}:${granularity}";
      }) byLabel
    ) k3snixImages.${cfg.workloads}
  );
in
{
  options.k3snix.node = {
    enable = lib.mkEnableOption "the k3snix benchmark node configuration";

    arm = lib.mkOption {
      type = lib.types.enum (
        [
          "vanilla"
          "lrscheduler"
          "lrscheduler-p2p"
        ]
        ++ hostStoreArms
      );
      description = "Benchmark arm this node runs (docs/evaluation.md, Arms).";
    };

    runtime = lib.mkOption {
      type = lib.types.enum [
        "containerd"
        "docker"
      ];
      default = "containerd";
      description = ''
        Container runtime: K3s's embedded containerd, or Docker through the
        bundled cri-dockerd (`--docker`), which matches the LRScheduler paper.
      '';
    };

    workloads = lib.mkOption {
      type = lib.types.enum [
        "ci"
        "bench"
      ];
      default = "ci";
      description = ''
        Which images the registry serves: the CI fixtures (nix/workloads.nix)
        or the bench workloads of the measured runs (nix/workloads-bench.nix).
        Matches the cluster file's `workloads` for hack/harness.py.
      '';
    };

    role = lib.mkOption {
      type = lib.types.enum [
        "server"
        "agent"
      ];
      description = "K3s role. Every cluster has one server and at least three agents.";
    };

    serverAddr = lib.mkOption {
      type = lib.types.str;
      default = "";
      example = "https://10.0.0.10:6443";
      description = "The server's private address; required on agents.";
    };

    tokenFile = lib.mkOption {
      type = lib.types.path;
      example = "/run/keys/k3s-token";
      description = "File holding the cluster join token; kept out of the store.";
    };

    privateInterface = lib.mkOption {
      type = lib.types.str;
      example = "wg0";
      description = ''
        Interface of the private network between nodes (the VPC NIC, or the
        WireGuard interface on netcup). Flannel runs over it, and the
        cluster, agent and registry ports are opened on it alone.
      '';
    };

    nodeIP = lib.mkOption {
      type = lib.types.str;
      example = "10.0.0.11";
      description = ''
        The node's address on privateInterface. Required: left unset, K3s
        advertises the address of the default-route interface, which is the
        public one on a cloud VM, while flannel and the firewall use the
        private one.
      '';
    };

    registry = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "10.0.0.10:5000";
      description = ''
        host:port of the in-cluster plain-HTTP registry serving the baseline
        OCI images. Both runtimes are told to pull from it over HTTP.
      '';
    };

    serveRegistry = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Run the registry on this node, at `registry` (its host must be
        nodeIP), and push every image of nix/images.nix into it.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        # Spegel is a containerd mirror; cri-dockerd pulls without one.
        assertion = p2p -> cfg.runtime == "containerd";
        message = "k3snix.node: lrscheduler-p2p needs the containerd runtime";
      }
      {
        assertion = cfg.role == "agent" -> cfg.serverAddr != "";
        message = "k3snix.node: an agent needs serverAddr";
      }
      {
        assertion = cfg.registry == null || builtins.match "[^:/]+:[0-9]+" cfg.registry != null;
        message = "k3snix.node.registry must be host:port, got ${toString cfg.registry}";
      }
      {
        assertion = cfg.serveRegistry -> cfg.registry == "${cfg.nodeIP}:${toString registryPort}";
        message = "k3snix.node.serveRegistry: registry must be nodeIP:port";
      }
    ];

    services.k3s = {
      enable = true;
      inherit (cfg) role serverAddr tokenFile;
      nodeIP = cfg.nodeIP;
      nodeLabel = [
        "k3snix.io/arm=${cfg.arm}"
        "k3snix.io/runtime=${cfg.runtime}"
      ];
      # The same components on every arm; ingress and the service load
      # balancer are unused and only add noise to the measurements.
      disable = lib.optionals (cfg.role == "server") [
        "traefik"
        "servicelb"
      ];
      extraFlags = [
        "--flannel-iface=${cfg.privateInterface}"
      ]
      ++ lib.optional (cfg.runtime == "docker") "--docker"
      ++ lib.optional (p2p && cfg.role == "server") "--embedded-registry";
      # Nothing is evicted during a run: the harness resets the stores and
      # image caches between runs (#60), so the kubelet must not remove
      # baseline images mid-run while nix keeps every store path. Image GC
      # runs at the high threshold, and the eviction manager also deletes
      # images when a disk signal fires. K3s's own defaults
      # (00-k3s-defaults.conf) set exactly these two signals to 5%; this file
      # is layered after them, and the kubelet ignores a "0%" threshold, so
      # no disk signal is left. Benchmark nodes need the disk headroom.
      extraKubeletConfig = {
        imageGCHighThresholdPercent = 100;
        imageGCLowThresholdPercent = 99;
        evictionHard = {
          "imagefs.available" = "0%";
          "nodefs.available" = "0%";
        };
      };
    };

    virtualisation.docker = lib.mkIf (cfg.runtime == "docker") {
      enable = true;
      # NixOS defaults to journald, which leaves cri-dockerd no log file to
      # link under /var/log/pods, so kubectl logs fails.
      logDriver = "json-file";
      daemon.settings = {
        insecure-registries = lib.optional (cfg.registry != null) cfg.registry;
        # The kubelet cannot rotate docker's logs, and json-file keeps them
        # all by default.
        log-opts = {
          max-size = "10m";
          max-file = "3";
        };
      };
    };

    environment.etc."rancher/k3s/registries.yaml" =
      lib.mkIf (cfg.registry != null && cfg.runtime == "containerd")
        {
          text = builtins.toJSON {
            mirrors.${cfg.registry}.endpoint = [ "http://${cfg.registry}" ];
          };
        };

    # The registry listens on the private address alone. enableDelete lets
    # the harness reset it between runs (#60).
    services.dockerRegistry = lib.mkIf cfg.serveRegistry {
      enable = true;
      listenAddress = cfg.nodeIP;
      port = registryPort;
      enableDelete = true;
    };
    # It can start before nodeIP is on the interface (scripted networking,
    # DHCP, WireGuard) and then fails to listen; try again.
    systemd.services.docker-registry.serviceConfig = lib.mkIf cfg.serveRegistry {
      Restart = "on-failure";
      RestartSec = 2;
      # The harness counts the OCI arms' bytes from the access log (#64), so
      # journald must not drop lines in a burst.
      LogRateLimitIntervalSec = 0;
    };

    # Pushes the images from their Nix-built archives on every boot; skopeo
    # skips blobs the registry already has.
    systemd.services.k3snix-registry-push = lib.mkIf cfg.serveRegistry {
      wantedBy = [ "multi-user.target" ];
      after = [ "docker-registry.service" ];
      requires = [ "docker-registry.service" ];
      serviceConfig.Type = "oneshot";
      serviceConfig.RemainAfterExit = true;
      path = [
        pkgs.skopeo
        pkgs.curl
      ];
      script = ''
        # --retry-all-errors: also while nodeIP is not on the interface yet,
        # which curl fails without retrying otherwise (exit 7).
        curl -sf --retry 30 --retry-all-errors --retry-delay 1 -o /dev/null http://${cfg.registry}/v2/
        ${lib.concatMapStrings (i: ''
          skopeo --insecure-policy copy -q --dest-tls-verify=false \
            docker-archive:${i.archive} docker://${cfg.registry}/${i.ref}
        '') images}
      '';
    };

    # Resets, seeds and snapshots this node's stores between runs (#60).
    environment.systemPackages = [
      (import ./store-state.nix {
        inherit pkgs hostStore;
        inherit (cfg)
          arm
          runtime
          registry
          serveRegistry
          ;
        k3s = config.services.k3s.package;
      })
      # Sets the tc limit of the bandwidth sweep (#65).
      (import ./shape.nix {
        inherit pkgs;
        iface = cfg.privateInterface;
      })
    ];

    # Host-store arms: the agent registers fetched paths through the nix
    # daemon and keeps one root per pod here (-gcroots-dir), so
    # nix-collect-garbage never removes a path a running pod needs.
    systemd.tmpfiles.rules = lib.optional hostStore "d /nix/var/nix/gcroots/k3snix 0755 root root -";
    nix.settings.experimental-features = [ "nix-command" ];
    # As with the kubelet's image GC: stores are reset between runs, never
    # collected during one.
    nix.gc.automatic = false;

    boot.kernelModules = [
      "br_netfilter"
      "overlay"
    ];
    # The kubelet refuses to start with swap on.
    swapDevices = lib.mkForce [ ];

    networking.firewall = {
      enable = true;
      # Flannel's VXLAN traffic fails the strict reverse-path check.
      checkReversePath = "loose";
      # Pods reach the agent on the node IP (an init container posts to
      # HOST_IP:9860) and each other through these.
      trustedInterfaces = [
        "cni0"
        "flannel.1"
      ];
      # Only SSH is open publicly; everything else listens on the private
      # network alone (docs/evaluation.md, Clusters).
      allowedTCPPorts = [ 22 ];
      interfaces.${cfg.privateInterface} = {
        allowedTCPPorts = [
          10250 # kubelet
          9860 # k3snix agent: peer cache and missing_bytes
        ]
        # Spegel serves layers to peers from each node's supervisor port.
        ++ lib.optional (cfg.role == "server" || p2p) 6443
        ++ lib.optional (registryPort != null) registryPort
        ++ lib.optional p2p 5001; # Spegel: peer discovery and layers
        allowedUDPPorts = [ 8472 ]; # flannel VXLAN
      };
    };
  };
}
