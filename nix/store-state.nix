# k3snix-store-state: puts one benchmark node into a scenario's starting
# store state and records what it holds (spec.md section 6.3, #60). The
# harness runs it as root on every node, over SSH, between runs:
#
#   k3snix-store-state reset                 drop every workload path and
#                                            baseline image; on the registry
#                                            node, push any missing image back
#   k3snix-store-state seed-closure ROOT     fetch ROOT's closure through the
#                                            node's agent (host-store arms)
#   k3snix-store-state seed-image LABEL G    pull k3snix-oci/LABEL:G from the
#                                            registry (OCI arms)
#   k3snix-store-state snapshot              print, as JSON, the store paths
#                                            outside the system closure and
#                                            the baseline images
#
# reset expects the workload pods to be gone already, and the harness
# restarts the agents afterwards so none serves or scores a path it no
# longer holds. skew is not seeded here: the harness deploys the v1 label as
# a real pod through the arm under test, waits for it to be Ready and
# deletes it; the node keeps the paths or image, since nothing is collected
# during a run.
{
  pkgs,
  k3s,
  arm,
  runtime,
  hostStore,
  registry,
  serveRegistry,
}:
pkgs.writeShellApplication {
  name = "k3snix-store-state";
  runtimeInputs = [
    pkgs.coreutils
    pkgs.curl
    pkgs.findutils
    pkgs.gnugrep
    pkgs.jq
    pkgs.nix
    pkgs.systemd
    k3s
  ]
  ++ pkgs.lib.optional (runtime == "docker") pkgs.docker;
  text = ''
    arm=${arm}
    runtime=${runtime}
    host_store=${if hostStore then "1" else "0"}
    registry=${if registry == null then "" else registry}
    serve_registry=${if serveRegistry then "1" else "0"}
    roots=/nix/var/nix/gcroots/k3snix

    die() { echo "k3snix-store-state: $*" >&2; exit 1; }

    # Baseline images on this node, as registry/k3snix-oci/label:granularity.
    images() {
      [ -n "$registry" ] || return 0
      if [ "$runtime" = docker ]; then
        docker images --format '{{.Repository}}:{{.Tag}}'
      else
        k3s crictl images -o json | jq -r '.images[].repoTags[]'
      fi | { grep -F "$registry/k3snix-oci/" || true; } | sort -u
    }

    # Remove one image. A deleted pod's stopped containers linger until the
    # kubelet's next cleanup and pin the image's layers, so a later pull
    # would find them locally: remove those first. No force, so an image a
    # running pod still uses fails the reset.
    rmi() {
      if [ "$runtime" = docker ]; then
        docker ps -aq --filter status=exited --filter "ancestor=$1" | xargs -r docker rm >/dev/null
        docker rmi "$1" >/dev/null
      else
        k3s crictl ps -aq --state exited --image "$1" | xargs -r k3s crictl rm >/dev/null
        k3s crictl rmi "$1" >/dev/null
      fi
    }

    # Valid store paths outside the running and booted systems.
    # Listed first, since comm cannot see a failed process substitution.
    workload_paths() {
      local all sys
      all=$(nix path-info --all) || return 1
      sys=$(nix-store -qR /run/current-system /run/booted-system) || return 1
      comm -23 <(sort <<<"$all") <(sort -u <<<"$sys")
    }

    case "''${1:-}" in
      reset)
        # Per-pod roots of pods already deleted, and seeded closures.
        rm -f "$roots"/*
        nix-collect-garbage >/dev/null || die "nix-collect-garbage failed"
        held=$(images) || die "cannot list the $runtime images"
        for ref in $held; do
          rmi "$ref" || die "cannot remove $ref: is a pod still using it?"
        done
        if [ "$serve_registry" = 1 ]; then
          # Idempotent: skopeo pushes only the blobs the registry lacks.
          systemctl restart k3snix-registry-push.service
        fi
        ;;
      seed-closure)
        [ "$#" -eq 2 ] || die "usage: seed-closure ROOT"
        [ "$host_store" = 1 ] || die "$arm has no host store; use seed-image"
        curl -sSf -X POST http://127.0.0.1:9860/v1/fetch \
          -d "$(jq -cn --arg r "$2" '{root: $r}')"
        echo
        ;;
      seed-image)
        [ "$#" -eq 3 ] || die "usage: seed-image LABEL GRANULARITY"
        [ -n "$registry" ] || die "no registry configured on this node"
        ref="$registry/k3snix-oci/$2:$3"
        if [ "$runtime" = docker ]; then docker pull -q "$ref" >/dev/null; else k3s crictl pull "$ref" >/dev/null; fi
        ;;
      snapshot)
        held=$(images) || die "cannot list the $runtime images"
        paths=$(workload_paths) || die "cannot list the store paths"
        jq -n --arg node "$(hostname)" --arg arm "$arm" --arg runtime "$runtime" \
          --arg taken "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
          --rawfile paths <(printf '%s' "$paths") --rawfile images <(printf '%s' "$held") \
          '{node: $node, arm: $arm, runtime: $runtime, taken: $taken,
            store_paths: ($paths | split("\n") | map(select(. != ""))),
            images: ($images | split("\n") | map(select(. != "")))}'
        ;;
      *)
        die "usage: reset | seed-closure ROOT | seed-image LABEL GRANULARITY | snapshot"
        ;;
    esac
  '';
}
