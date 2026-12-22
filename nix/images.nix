# OCI images of the pinned workloads, for the layer-level baselines.
#
# Every image is built from the same root store path as the closure manifest
# of its label (workloads.nix), so an image carries exactly the store paths of
# that closure and nothing else: contents is empty, and the root enters the
# image only through the config's Env, whose references pull in its closure.
# The one extra layer buildLayeredImage always adds (the customisation layer)
# is identical in every image. It holds /k3snix-sleep, a static binary that
# only waits, so a pod can run any image, even a closure of data files: the
# harness runs it as the container command (#59). Host-store pods get the
# same from their preloaded runner image, and here it costs one small layer
# that a node pulls once.
#
# Two granularities, both from buildLayeredImage so the tar format, mtimes and
# ownership are the same and only the layering differs:
#   fine   one layer per store path (no closure exceeds maxLayers)
#   coarse every store path in one layer, an explicitly flattened image
{
  pkgs,
  # label -> root; the CI fixtures, or the bench workloads (#64).
  workloads ? import ./workloads.nix { inherit pkgs; },
}:

let
  lib = pkgs.lib;

  # Waits until killed. Static and stripped, so it references no store path.
  sleep = pkgs.pkgsStatic.runCommandCC "k3snix-sleep" { } ''
    printf '#include <unistd.h>\nint main(void) { for (;;) pause(); }\n' > sleep.c
    $CC -Os -s -o $out sleep.c
  '';

  image =
    granularity: label: root:
    pkgs.dockerTools.buildLayeredImage (
      {
        name = "k3snix-oci/${label}";
        tag = granularity;
        contents = [ ];
        extraCommands = "cp ${sleep} k3snix-sleep";
        config.Env = [ "K3SNIX_ROOT=${root}" ];
      }
      // lib.optionalAttrs (granularity == "fine") { maxLayers = 100; }
      // lib.optionalAttrs (granularity == "coarse") {
        layeringPipeline = [
          [ "popularity_contest" ]
          [
            "limit_layers"
            1
          ]
        ];
      }
    );

  granularities = [
    "fine"
    "coarse"
  ];
in
lib.genAttrs granularities (g: lib.mapAttrs (image g) workloads)
