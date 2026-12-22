# Shapes this node's links to the others for the bandwidth sweep (#65):
#
#   k3snix-shape MBPS   limit egress on the private interface to MBPS
#   k3snix-shape off    remove the limit
#   k3snix-shape show   print the limit in Mbit/s, or "off"
#
# Every node limits its own egress, so every inter-node link (peers, origin,
# registry, pod traffic over flannel) is held to MBPS in each direction.
# hack/harness.py sets the cluster file's shaped_mbps on every node before a
# run and reads it back, so a result never records a limit that was not in
# force.
{ pkgs, iface }:
pkgs.writeShellApplication {
  name = "k3snix-shape";
  runtimeInputs = [
    pkgs.iproute2
    pkgs.jq
  ];
  text = ''
    iface=${iface}
    case "''${1:-}" in
      off)
        # Deleting the default qdisc fails; that is already "off".
        tc qdisc del dev "$iface" root 2>/dev/null || true
        ;;
      show)
        # tc reports the tbf rate in bytes per second.
        tc -j qdisc show dev "$iface" root |
          jq -r 'map(select(.kind == "tbf")) | if length == 0 then "off" else .[0].options.rate * 8 / 1e6 | tostring end'
        ;;
      *)
        [[ "''${1:-}" =~ ^[0-9]+(\.[0-9]+)?$ ]] && [[ ! "$1" =~ ^0+(\.0+)?$ ]] ||
          { echo "usage: k3snix-shape MBPS (above 0) | off | show" >&2; exit 2; }
        # A 64 KiB bucket is above rate/HZ for every rate of the sweep, and
        # 100 ms of queue keeps TCP from timing out on the slow end.
        tc qdisc replace dev "$iface" root tbf rate "$1mbit" burst 64kb latency 100ms
        ;;
    esac
  '';
}
