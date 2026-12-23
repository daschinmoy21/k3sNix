# Shared by the NixOS VM tests: the origin VM, and Python helpers that each
# testScript starts with.
{
  pkgs,
  k3snix,
  closures,
}:
{
  # Holds the pinned closures and serves them, -catalog-only, like the
  # cluster origin. The manifests reference every path they describe, so the
  # origin's store holds all of them.
  origin = {
    virtualisation.useNixStoreImage = true;
    virtualisation.writableStore = true;
    virtualisation.memorySize = 512;
    networking.firewall.allowedTCPPorts = [ 9877 ];
    environment.etc."k3snix-catalog".source = "${closures}/manifests";
    systemd.services.k3snix-origin = {
      wantedBy = [ "multi-user.target" ];
      path = [ pkgs.nix ];
      serviceConfig.ExecStart = "${k3snix}/bin/k3snix-agent -listen=:9877 -store=/nix/store -catalog=${closures}/manifests -catalog-only -nar-compression=gzip";
    };
  };

  pythonHelpers = ''
    import json


    def copy_catalog(dst):
        # Copied from the origin as text: naming the manifests in a test
        # script would put every path they reference into each VM's store
        # (the driver adds the script's references), leaving nothing to fetch.
        dst.succeed("mkdir -p /catalog")
        manifests = {}
        for name in origin.succeed("ls /etc/k3snix-catalog").split():
            data = origin.succeed(f"cat /etc/k3snix-catalog/{name}")
            dst.succeed(f"cat > /catalog/{name} <<'EOF'\n{data}\nEOF")
            manifests[name.removesuffix(".json")] = json.loads(data)
        return manifests


    def hoststore_pod(template, name, root, command, scheduler, node=None):
        # deploy/examples/hello-hoststore.yaml for a Nix node, with the
        # k3snix:nix image and the host's /nix/store. Every swap must match,
        # so a change to the example fails here and not as a pod timeout.
        swaps = [
            ("name: hoststore-app", f"name: {name}"),
            ("k3snix.io/root: ROOT", f"k3snix.io/root: {root}"),
            ('command: ["$(ROOT)/bin/hello"]', f"command: {json.dumps(command)}"),
            ("schedulerName: k3snix", f"schedulerName: {scheduler}"),
            ("image: k3snix:dev", "image: k3snix:nix"),
            ("path: /var/lib/k3snix/store", "path: /nix/store"),
        ]
        if node:
            swaps.append(("restartPolicy: Never",
                          f"restartPolicy: Never\n  nodeSelector:\n    kubernetes.io/hostname: {node}"))
        for old, new in swaps:
            assert old in template, f"{old!r} is no longer in deploy/examples/hello-hoststore.yaml"
            template = template.replace(old, new)
        return template
  '';

  # Apart, since pythonHelpers needs the origin VM, which the P2P test has not.
  harnessHelpers = ''
    def run_harness(server, workers, runtime, registry, manifests):
        # hack/harness.py (#59): churn once on every arm the cluster runs,
        # with the CI workloads; every pod must get Ready.
        import runpy, shlex, tempfile, types
        # By path: the driver's type check cannot follow a runtime sys.path.
        harness = types.SimpleNamespace(**runpy.run_path("${../../hack}/harness.py"))
        res = harness.results

        def vm_kubectl(args, stdin=None):
            cmd = "kubectl " + shlex.join(args)
            if stdin is not None:
                cmd += f" <<'K3SNIX_EOF'\n{stdin}\nK3SNIX_EOF"
            return server.succeed(cmd)

        vms = {"server": server, **workers}
        spec = {"name": "local", "runtime": runtime, "workloads": "ci", "registry": registry,
                "catalog": "-", "rtt_ms": None, "bandwidth_mbps": None, "shaped_mbps": None,
                "nodes": [{"name": "server", "ssh": "-", "cpus": 2, "memory_mib": 2048, "worker": False}]
                + [{"name": w, "ssh": "-", "cpus": 2, "memory_mib": 1536, "worker": True} for w in workers]}
        cluster = harness.Cluster(spec, vm_kubectl, lambda n, cmd: vms[n["name"]].succeed(cmd))
        cluster._manifests = manifests
        out = tempfile.mkdtemp()
        runs = harness.plan(["churn"], 1, 7, runtime, kind=cluster.kind())
        assert runs, "no arm to run"
        for arm, g, scenario, rep in runs:
            print(harness.run(cluster, arm, g, scenario, 7, rep, gap=1.0, out=out, timeout=300,
                              commit="vm-test"))
        docs = res.load([out])
        assert sorted((d["run"]["arm"], d["run"]["granularity"]) for d in docs) == \
            sorted((a, g) for a, g, _, _ in runs), docs
        for d in docs:
            # #101: the k3snix arm records its extender's -scale-bytes, read
            # from the cluster; deploy/30-extender.yaml runs held-share (0).
            if d["run"]["arm"] == "k3snix":
                assert d["run"]["scale_bytes"] == 0, d["run"]
            for p in d["pods"]:
                assert p["ready_s"] is not None, (d["run"]["b"], p)
                assert None not in (p["bytes_origin"], p["bytes_peer"], p["local_hits"]), (d["run"]["b"], p)
                if d["run"]["arm"] in harness.HOST_STORE:
                    assert p["nar_bytes_origin"] is not None, p
            # #64: every arm reports its bytes and the cluster metrics.
            m, moved = d["cluster"], sum(p["bytes_origin"] + p["bytes_peer"] for p in d["pods"])
            host_store = d["run"]["arm"] in harness.HOST_STORE
            assert moved > 0 and 0 <= m["cache_hit_ratio"] < 1, d
            assert 0 < m["warmest_cpu"] <= 1 and m["balance_std"] >= 0, d
            assert m["store_bytes" if host_store else "image_store_bytes"] > 0, d
            assert (m["predicted_bytes"], m["fetched_bytes"]) == (None, None) if not host_store \
                else m["predicted_bytes"] >= m["fetched_bytes"] > 0, d
        print(res.table(docs))
  '';
}
