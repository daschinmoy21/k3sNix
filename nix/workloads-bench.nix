# Production-like workloads for hack/bench, beside the small CI fixtures in
# workloads.nix (which stay byte-identical: the k3d smoke's exact metrics
# depend on them).
#
# The real software comes from three commits of the nixos-26.05 channel,
# one week apart, all prebuilt on cache.nixos.org:
#
#   old   2026-11-14  ac9f11f4
#   prev  2026-11-21  27fe68d2  glibc, openssl and gcc changed since old,
#                               so every path of nginx was rebuilt
#   next  2026-11-28  e7f6af21  only nginx itself changed since prev
#
# so nginx-old -> nginx-prev is a mass rebuild (a node holding the old
# version saves nothing) and nginx-prev -> nginx-next is a point release
# (one path, about 2 MiB of a 51 MiB closure). curl and redis come from the
# next commit; curl shares glibc and its libraries with nginx-next (about
# 55% of curl), but links OpenSSL 3 where nginx links OpenSSL 4. Nothing
# here is overridden: an override would miss the binary cache and build
# from source.
#
# dense-v1 and dense-v2 are a synthetic ladder like churn, but of seeded
# pseudo-random bytes that gzip cannot shrink, so wire-byte comparisons
# against gzipped OCI layers are fair. The zero-filled churn ladder stays
# as the compression best case.
#
# Sets: `bench` is what hack/bench runs by default and CI builds; `large`
# adds a Python data stack (about 430 MiB) for bandwidth and disk runs on
# our own machines.
{
  pkgs,
  old,
  prev,
  next,
}:

let
  # kib KiB of deterministic bytes: SHA-256 in counter mode over the name.
  denseBlob =
    name: kib:
    pkgs.runCommand name { nativeBuildInputs = [ pkgs.python3 ]; } ''
      mkdir -p $out
      python3 - "$out/${name}" ${toString kib} "${name}" <<'PY'
      import hashlib, sys
      path, kib, seed = sys.argv[1], int(sys.argv[2]), sys.argv[3].encode()
      with open(path, "wb") as f:
          for i in range(kib * 1024 // 32):
              f.write(hashlib.sha256(seed + i.to_bytes(8, "little")).digest())
      PY
    '';

  denseVersion =
    v:
    pkgs.runCommand "dense-version-v${v}" { } ''
      mkdir -p $out
      echo v${v} > $out/version
    '';

  denseBase = denseBlob "dense-base" 1024;

  dense =
    v: extra:
    pkgs.symlinkJoin {
      name = "dense-v${v}";
      paths = [
        denseBase
        (denseVersion v)
      ]
      ++ extra;
    };

  bench = {
    "dense-v1" = dense "1" [ ];
    "dense-v2" = dense "2" [ (denseBlob "dense-payload-256" 256) ];
    "nginx-old" = old.nginx;
    "nginx-prev" = prev.nginx;
    "nginx-next" = next.nginx;
    "curl-next" = next.curl.bin;
    "redis-next" = next.redis;
  };
in
{
  inherit bench;
  large = bench // {
    "py-numpy" = next.python3.withPackages (ps: [ ps.numpy ]);
  };
}
