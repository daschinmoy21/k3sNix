{
  description = "K3sNix: place K3s pods using Nix store-path inventory";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    nix-snapshotter.url = "github:pdtpartners/nix-snapshotter";
    # Three nixos-26.05 commits a week apart, for the production-like bench
    # workloads (nix/workloads-bench.nix). Only the bench packages use them.
    nixpkgs-bench-old.url = "github:NixOS/nixpkgs/ac9f11f49cec3a6e035ce1bb25da2250a9995b78";
    nixpkgs-bench-prev.url = "github:NixOS/nixpkgs/27fe68d2add1f660c1b5c41b57eda5390ceba5a4";
    nixpkgs-bench-next.url = "github:NixOS/nixpkgs/e7f6af21a896e26acd76b5f7325882c0696709e5";
    # Real clusters (#62): disk layout, and installing over SSH.
    disko.url = "github:nix-community/disko";
    disko.inputs.nixpkgs.follows = "nixpkgs";
    nixos-anywhere.url = "github:nix-community/nixos-anywhere";
    nixos-anywhere.inputs.nixpkgs.follows = "nixpkgs";
    nixos-anywhere.inputs.disko.follows = "disko";
  };

  outputs =
    {
      self,
      nixpkgs,
      nix-snapshotter,
      nixpkgs-bench-old,
      nixpkgs-bench-prev,
      nixpkgs-bench-next,
      disko,
      nixos-anywhere,
    }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      lib = pkgs.lib;

      src = lib.fileset.toSource {
        root = ./.;
        fileset = lib.fileset.unions [
          ./go.mod
          ./cmd
          ./internal
          ./testdata
        ];
      };

      k3snix = pkgs.buildGoModule {
        pname = "k3snix";
        version = "0.1.0";
        inherit src;
        vendorHash = null;
        env.CGO_ENABLED = "0";
        subPackages = [
          "cmd/agent"
          "cmd/extender"
          "cmd/bench"
        ];
        ldflags = [
          "-s"
          "-w"
        ];
        postInstall = ''
          mv $out/bin/agent $out/bin/k3snix-agent
          mv $out/bin/extender $out/bin/k3snix-extender
          mv $out/bin/bench $out/bin/k3snix-bench
        '';
        meta.mainProgram = "k3snix-bench";
      };

      k3snixWrapped = pkgs.symlinkJoin {
        name = "k3snix-wrapped";
        paths = [ k3snix ];
        nativeBuildInputs = [ pkgs.makeWrapper ];
        postBuild = ''
          wrapProgram $out/bin/k3snix-agent --prefix PATH : ${lib.makeBinPath [ pkgs.nix ]}
          wrapProgram $out/bin/k3snix-extender --prefix PATH : ${lib.makeBinPath [ pkgs.nix ]}
          wrapProgram $out/bin/k3snix-bench --prefix PATH : ${lib.makeBinPath [ pkgs.nix ]}
        '';
      };

      image = pkgs.dockerTools.buildLayeredImage {
        name = "k3snix";
        tag = "dev";
        contents = [ k3snix ];
        config = {
          Entrypoint = [ "/bin/k3snix-agent" ];
        };
      };

      # The LRScheduler baseline as a scheduler image (deploy/32-lrscheduler.yaml).
      imageLrscheduler = pkgs.dockerTools.buildLayeredImage {
        name = "lrscheduler";
        tag = "nix";
        contents = [ lrscheduler ];
        config.Entrypoint = [
          "/bin/lrscheduler"
          "--config=/share/lrscheduler/config.yaml"
        ];
      };

      # The agent for Nix nodes (-materialize=nix): it ships nix, which
      # imports fetched paths through the host's nix-daemon socket. The host
      # store is mounted elsewhere (-store=/host/nix/store), so this image's
      # own /nix/store, holding nix itself, stays visible.
      imageNix = pkgs.dockerTools.buildLayeredImage {
        name = "k3snix";
        tag = "nix";
        contents = [
          k3snixWrapped
          pkgs.nix
          pkgs.bashInteractive
          pkgs.coreutils
        ];
        extraCommands = ''
          mkdir -m 1777 tmp
        '';
        config = {
          Entrypoint = [ "/bin/k3snix-agent" ];
          Env = [
            "NIX_REMOTE=daemon"
            "HOME=/tmp"
            "PATH=/bin"
          ];
        };
      };

      # The LRScheduler baseline (#56): upstream kube-scheduler with its Score
      # plugin, a separate Go module so the main one has no Kubernetes
      # dependencies. The build runs its unit tests.
      lrscheduler = pkgs.buildGoModule {
        pname = "lrscheduler";
        version = "0.1.0";
        src = ./baselines/lrscheduler;
        vendorHash = "sha256-EFBeS4uS2/bhwK1Lo+4UzNIyvsb+AHW2NMPp6vpJBa4=";
        env.CGO_ENABLED = "0";
        # "." too, so the check phase runs the plugin's tests.
        subPackages = [
          "."
          "cmd/lrscheduler"
        ];
        ldflags = [
          "-s"
          "-w"
        ];
        postInstall = "install -Dm644 config.yaml $out/share/lrscheduler/config.yaml";
      };

      closures = pkgs.callPackage ./nix/closures.nix {
        nixpkgsRev = nixpkgs.rev or "";
      };

      # OCI images of the same workloads, and the store-path versus layer
      # comparison computed from both (docs/comparison.md).
      ociImages = import ./nix/images.nix { inherit pkgs; };

      comparison = import ./nix/comparison.nix {
        inherit pkgs k3snix closures;
        images = ociImages;
      };

      # Production-like workloads for hack/bench. Not in checks: they pull
      # a few hundred MiB from cache.nixos.org.
      benchWorkloads = import ./nix/workloads-bench.nix {
        inherit pkgs;
        old = nixpkgs-bench-old.legacyPackages.${system};
        prev = nixpkgs-bench-prev.legacyPackages.${system};
        next = nixpkgs-bench-next.legacyPackages.${system};
      };
      closuresBench = import ./nix/closures-bench.nix {
        inherit pkgs;
        workloads = benchWorkloads.bench;
      };
      # The same images of the bench workloads, for the OCI arms of the
      # measured runs (#64), and the gate 10 check that each holds exactly
      # its closure: nix build .#bench-images-check
      ociImagesBench = import ./nix/images.nix {
        inherit pkgs;
        workloads = benchWorkloads.bench;
      };
      benchImagesCheck = pkgs.runCommand "bench-images-check" {
        # The workload paths must be readable for nar-gzip to dump them.
        roots = pkgs.lib.attrValues benchWorkloads.bench;
      } ''
        set -euo pipefail
        ${pkgs.lib.concatStrings (
          pkgs.lib.flatten (
            pkgs.lib.mapAttrsToList (
              g: byLabel:
              pkgs.lib.mapAttrsToList (label: img: ''
                mkdir -p $out/${g}
                ${k3snix}/bin/k3snix-bench oci-layers -label ${label} -granularity ${g} ${img} > $out/${g}/${label}.json
              '') byLabel
            ) ociImagesBench
          )
        )}
        ${k3snix}/bin/k3snix-bench nar-gzip -manifests ${closuresBench}/manifests > $out/nar-gzip.json
        ${k3snix}/bin/k3snix-bench compare -check-only -manifests ${closuresBench}/manifests -images $out \
          -nar-gzip $out/nar-gzip.json
      '';
      closuresBenchLarge = import ./nix/closures-bench.nix {
        inherit pkgs;
        workloads = benchWorkloads.large;
        name = "closure-manifests-bench-large";
      };

      goTests = pkgs.runCommand "k3snix-go-test" {
        nativeBuildInputs = [ pkgs.go ];
        inherit src;
      } ''
        export GOCACHE=$NIX_BUILD_TOP/go-cache
        export GOPATH=$NIX_BUILD_TOP/gopath
        export GO111MODULE=on
        export CGO_ENABLED=0
        mkdir src
        cp -r $src/. src/
        chmod -R u+w src
        cd src
        go test ./...
        touch $out
      '';
    in
    {
      packages.${system} = {
        inherit
          k3snix
          k3snixWrapped
          image
          imageNix
          imageLrscheduler
          closures
          comparison
          lrscheduler
          ;
        closures-bench = closuresBench;
        bench-images-check = benchImagesCheck;
        closures-bench-large = closuresBenchLarge;
        # Upstream static binary: mount this file alone into Alpine dind nodes.
        # Keep in step with pkgs.k3s; the live script verifies the versions.
        k3s-static = pkgs.fetchurl {
          url = "https://github.com/k3s-io/k3s/releases/download/v1.36.4%2Bk3s1/k3s";
          # Recursive hash because executable=true; upstream file SHA256:
          # 835873f37245fc615f547a2fe2af9402a347875f13fa64a1f136de644955ea3f
          hash = "sha256-FqkykQd8H08lobR7tc63XhJHBofnt0jUQhtwUCAMzcg=";
          executable = true;
        };
        default = k3snix;
        nix-snapshotter = nix-snapshotter.packages.${system}.nix-snapshotter;
      };

      legacyPackages.${system} = {
        # The OCI images by granularity and label, e.g. .#ociImages.fine.share-a
        inherit ociImages ociImagesBench;

        # NixOS VM tests. They need KVM, so they stay out of
        # `nix flake check` and CI: nix build .#tests.agent-nix -L
        tests = {
          agent-nix = import ./nix/tests/agent-nix.nix {
            inherit pkgs k3snix imageNix closures;
          };
          node-eviction = import ./nix/tests/node-eviction.nix {
            inherit pkgs;
            nodeModule = self.nixosModules.node;
          };
        }
        # Host-store pods on each runtime (#53): nix build .#tests.hoststore-docker -L
        // pkgs.lib.genAttrs' [ "containerd" "docker" ] (runtime: {
          name = "hoststore-${runtime}";
          value = import ./nix/tests/hoststore.nix {
            inherit pkgs k3snix imageNix closures runtime;
            nodeModule = self.nixosModules.node;
          };
        })
        # 1 server + 3 workers, both host-store arms (#54): nix build .#tests.cluster-containerd -L
        // pkgs.lib.genAttrs' [ "containerd" "docker" ] (runtime: {
          name = "cluster-${runtime}";
          value = import ./nix/tests/cluster.nix {
            inherit pkgs k3snix imageNix imageLrscheduler closures runtime;
            nodeModule = self.nixosModules.node;
          };
        })
        # B3, layers shared through K3s's embedded registry mirror (#88): nix build .#tests.p2p -L
        // {
          p2p = import ./nix/tests/p2p.nix {
            inherit pkgs k3snix imageLrscheduler closures;
            nodeModule = self.nixosModules.node;
          };
        };
      };

      apps.${system} = {
        agent = {
          type = "app";
          program = "${k3snixWrapped}/bin/k3snix-agent";
        };
        extender = {
          type = "app";
          program = "${k3snixWrapped}/bin/k3snix-extender";
        };
        bench = {
          type = "app";
          program = "${k3snix}/bin/k3snix-bench";
        };
      };

      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          go
          gopls
          gotools
          k3d
          k3s
          kubectl
          minikube
          docker
          jq
          curl
          python3
          nix
          gnused
          skopeo
          # hack/provision.py; gcloud comes from the Google Cloud SDK.
          nixos-anywhere.packages.${system}.default
          nixos-rebuild
          wireguard-tools
        ];
        shellHook = ''
          echo "k3snix dev shell (go $(go version | cut -d' ' -f3))"
        '';
      };

      # The node configuration every benchmark cluster shares, one variant
      # per arm and runtime (nix/node.nix, docs/evaluation.md).
      # The images come from this flake's nixpkgs, as the catalog's closures
      # do, whatever nixpkgs a cluster builds its nodes from.
      nixosModules.node = {
        imports = [ ./nix/node.nix ];
        _module.args.k3snixImages = {
          ci = ociImages;
          bench = ociImagesBench;
        };
      };

      # A node on a real machine (#62): the node module plus disks, boot,
      # network, SSH and netcup's WireGuard (nix/cluster-node.nix).
      nixosModules.cluster-node = {
        imports = [
          disko.nixosModules.disko
          self.nixosModules.node
          ./nix/cluster-node.nix
        ];
        _module.args.k3snixComponents = {
          inherit k3snix;
          images = [
            imageNix
            imageLrscheduler
          ];
          catalogs = {
            ci = closures;
            bench = closuresBench;
          };
        };
      };

      # One NixOS configuration per node of a cluster file written by
      # hack/provision.py, which builds its cluster's flake from this.
      lib.clusterNodes = import ./nix/cluster.nix {
        inherit nixpkgs;
        modules = [ self.nixosModules.cluster-node ];
      };

      nixosModules.k3s-with-snapshotter =
        { lib, ... }:
        {
          imports = [ nix-snapshotter.nixosModules.default ];
          nixpkgs.overlays = [ nix-snapshotter.overlays.default ];
          services.nix-snapshotter.enable = lib.mkDefault true;
          virtualisation.containerd = {
            enable = lib.mkDefault true;
            nixSnapshotterIntegration = lib.mkDefault true;
          };
        };

      overlays.default = final: prev: {
        k3snix = k3snix;
      };

      checks.${system} = {
        inherit goTests;
        k3snix = k3snix;
        inherit lrscheduler;
        closures = closures;
        comparison = comparison;
        nodeVariants = import ./nix/node-variants.nix {
          inherit pkgs nixpkgs;
          nodeModule = self.nixosModules.node;
        };
        clusterNodes = import ./nix/cluster-check.nix {
          inherit pkgs;
          clusterNodes = self.lib.clusterNodes;
        };
      };
    };
}
