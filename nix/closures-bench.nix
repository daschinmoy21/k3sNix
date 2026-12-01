# Closure manifests of the bench workloads (workloads-bench.nix), in the
# same format as closures.nix, so the agents, origin and extender load them
# as their catalog. Output:
#   manifests/<label>.json  path, narSize, narHash, references per label
#   summary.json            sizes, the transfer of every scenario, gzip
#                           ratios of the dense blobs
#
# A scenario is a node that holds the `have` closures and must hold `want`:
# its transfer is the narSize of every path of `want` it lacks. hack/bench
# checks each fetch against these numbers exactly.
#
# The build fails if a scenario stops being what it claims: the nginx point
# release must move one or a few paths under 10% of the closure, the mass
# rebuild must move every path, curl must share glibc and its libraries
# with nginx, and the dense blobs must stay incompressible.
{
  pkgs,
  workloads,
  name ? "closure-manifests-bench",
}:

let
  lib = pkgs.lib;
  scenarios = [
    {
      name = "nginx-rebuild";
      have = [ "nginx-old" ];
      want = "nginx-prev";
    }
    {
      name = "nginx-update";
      have = [ "nginx-prev" ];
      want = "nginx-next";
    }
    {
      name = "curl-after-nginx";
      have = [ "nginx-next" ];
      want = "curl-next";
    }
    {
      name = "redis-after-nginx-curl";
      have = [
        "nginx-next"
        "curl-next"
      ];
      want = "redis-next";
    }
    {
      name = "dense-update";
      have = [ "dense-v1" ];
      want = "dense-v2";
    }
  ];
in
pkgs.runCommand name
  {
    __structuredAttrs = true;
    nativeBuildInputs = [
      pkgs.python3
      pkgs.gzip
    ];
    exportReferencesGraph = builtins.mapAttrs (_: root: [ root ]) workloads;
    roots = workloads;
    scenarios = builtins.toJSON scenarios;
  }
  ''
    set -euo pipefail
    mkdir -p "$out/manifests"

    # gzip -9 of each dense blob, to prove it does not compress.
    declare -A gz=()
    for f in $(python3 -c 'import json,os; a=json.load(open(os.environ["NIX_ATTRS_JSON_FILE"])); print(" ".join(a["roots"].values()))'); do
      for blob in "$f"/dense-*; do
        [ -f "$blob" ] || continue
        b=$(basename "$blob")
        [ -n "''${gz[$b]:-}" ] && continue
        gz[$b]="$(stat -L -c %s "$blob") $(gzip -9 -c "$blob" | wc -c)"
      done
    done
    for b in "''${!gz[@]}"; do echo "$b ''${gz[$b]}"; done > gzip.txt

    python3 ${./closures-bench.py} "$NIX_ATTRS_JSON_FILE" gzip.txt "$out"
  ''
