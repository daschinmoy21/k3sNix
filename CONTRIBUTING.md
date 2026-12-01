# Contributing

## Workflow

Do not push to `main` directly. Open a pull request for every change, even
small ones. Branch off `main`, commit your work, and raise a PR against
`main`.

```sh
git checkout -b <your-branch>
git commit -m "<message>"
git push -u origin <your-branch>
```

PRs are reviewed before merge. Keep PRs focused on one change where
practical.

## Development

Everything is pinned by the flake. Run `direnv allow` to load the dev shell,
or `nix develop` directly.

Before opening a PR, make sure these pass:

```sh
hack/test unit      # gofmt, go vet, go test -race
hack/test scripts   # hack/ scripts and the CI metrics comparison
nix build .#k3snix
nix flake check
```

If you touched the agent, extender, deploy manifests or closures, also run
the simulated clusters CI will run on your PR (see [docs/ci.md](docs/ci.md)):

```sh
hack/test k3d       # three-node k3d smoke, needs Docker
hack/test vm        # NixOS VM tests, needs /dev/kvm
```

CI posts a PR comment comparing the k3d run's byte counters, placement,
image sizes, memory and CPU with `main`. A deliberate change to any of them
needs the `expected-metrics-change` label; `e2e-full` runs every suite.

If you touched the NixOS module or closures, rebuild the flake outputs and also run
`nix build .#closures`.
