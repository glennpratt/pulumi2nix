# pulumi2nix

Pure Nix Pulumi environments driven by `uv.lock`.

Pulumi normally downloads resource provider plugins (`pulumi-resource-*`
binaries) over the network at runtime — invisible to Nix, unpinned, and
broken inside sandboxes. `pulumi2nix` makes `uv.lock` the single source of
truth: the exact provider binaries matching your Python SDK versions are
fetched as fixed-output Nix derivations and installed into Pulumi's native
plugin cache layout, so `pulumi up` never touches the network for plugins
and never warns about `$PATH` fallbacks.

```
[ uv.lock ] ──pulumi2nix-lock──► [ pulumi-lock.json ] ──mkPulumiEnv──► wrapped `pulumi`
     │                                                                    ▲
     └──────────────────────uv2nix──────────► pythonEnv ──────────────────┘
```

## Usage

1. Generate `pulumi-lock.json` next to your `uv.lock` (re-run after `uv lock`
   changes your Pulumi SDKs):

   ```sh
   nix run github:glennpratt/pulumi2nix#pulumi2nix-lock
   ```

   In CI, `pulumi2nix-lock --check` verifies the committed file instead of
   writing: exit 1 with a diff when `uv.lock` has drifted.

   It reads each Pulumi provider wheel pinned in `uv.lock` (verified against
   the lockfile's sha256), extracts the embedded `pulumi-plugin.json`
   (the authoritative plugin name/version — PyPI version strings can
   diverge), and records SRI hashes for the plugin tarball on each platform.
   No manual hash copy-pasting, no fake-hash build failures.

   It also pins the official **pulumi CLI release** at the exact `pulumi`
   SDK version from `uv.lock` (a `cli` section in the lock). That release
   bundles the CLI together with its language hosts
   (`pulumi-language-python` et al.), which Pulumi discovers warning-free
   next to its own binary — so SDK, CLI, and language host can never drift
   apart. Pass `pulumi = pkgs.pulumi;` to `mkPulumiEnv` to use the nixpkgs
   CLI instead (the nixpkgs python language host is then linked through the
   plugin store).

2. Build the wrapped CLI in your flake — no `Pulumi.yaml` changes, no extra
   venv contents; a plain `runtime: python` project works as-is:

   ```nix
   {
     inputs.pulumi2nix.url = "github:glennpratt/pulumi2nix";

     outputs = { self, nixpkgs, pulumi2nix, ... }: {
       packages.x86_64-linux.pulumi = pulumi2nix.lib.mkPulumiEnv {
         pkgs = nixpkgs.legacyPackages.x86_64-linux;
         pythonEnv = myUv2nixVenv;   # your uv2nix virtualenv
         lockFile = ./pulumi-lock.json;
       };
     };
   }
   ```

   pulumi2nix's only input is `nixpkgs` (`lib` is pkgs-agnostic; the
   uv2nix stack used by its examples and checks lives in the `dev/`
   subflake, not in your lock). Dedupe with the usual one-liner:
   `inputs.pulumi2nix.inputs.nixpkgs.follows = "nixpkgs";`

   The language host auto-selects its **uv toolchain** (it sees `uv.lock`);
   the wrapper makes that work purely: `UV_PROJECT_ENVIRONMENT` points uv at
   the Nix venv, and a `uv` shim on the wrapper's PATH turns
   `uv sync --inexact` — the pre-launch freshness check that would otherwise
   try to rewrite the read-only store venv — into the no-op it semantically
   is (Nix already guarantees the venv matches `uv.lock`). Plugin discovery
   in uv mode reads `uv.lock` directly, so the venv needs no `pip`.

The wrapper symlinks the immutable plugin directories from the Nix store
into your (writable) `PULUMI_HOME` at startup, exports
`PULUMI_PYTHON_CMD` and `PULUMI_DISABLE_AUTOMATIC_PLUGIN_ACQUISITION=true`,
then execs the real CLI. Anything missing fails fast instead of silently
downloading.

See [examples/random](examples/random) for a complete working project; the
dev flake's checks (`nix flake check ./dev`) run `pulumi preview` against it
fully offline inside the Nix build sandbox.

## Choosing where providers come from

By default every provider is the official release binary. Each one can instead
come from somewhere else:

| `from` | The provider is |
| --- | --- |
| `release` | the official release binary (default) |
| `source` | built by your `recipe`, using the source and hashes in the lock |
| `nix` | exactly the `package` your flake passes |

Choose in `Pulumi.yaml`, next to `uv.lock`, then re-run `pulumi2nix-lock`:

```yaml
name: my-project
runtime: python
pulumi2nix:
  providers:
    random:
      from: source
    internal:
      from: nix
```

and supply what Nix needs to build them:

```nix
pulumi2nix.lib.mkPulumiEnv {
  inherit pkgs pythonEnv;
  lockFile = ./pulumi-lock.json;

  providers.random.recipe = { version, source, ... }:
    builders.mkTerraformBridgeProvider (source // {
      inherit version;
      cmdGen = "pulumi-tfgen-random";
      cmdRes = "pulumi-resource-random";
      extraLdflags = [
        "-X github.com/pulumi/pulumi-random/provider/v4/pkg/version.Version=v${version}"
      ];
    });
  providers.internal.package = myProvider;
}
```

- **The lock still decides the version.** A recipe is called with the locked
  version, and a package of any other version is an error.
- **Nothing falls back.** A provider from source without a recipe is an error,
  never a silent download of the upstream binary.
- A recipe or package must have `bin/pulumi-resource-<name>`.
- This covers provider plugins only. The Pulumi CLI is still the official
  release unless you pass `pulumi`.

pulumi2nix ships no recipes; `builders` above is
[UnstoppableMango/pulumi2nix](https://github.com/UnstoppableMango/pulumi2nix),
whose packages have the right shape. The lock's `source` has the arguments that
`fetchFromGitHub` and `buildGoModule` take (`owner`, `repo`, `rev`,
`fetchSubmodules`, `hash`, `vendorHash`), so most recipes can pass it straight
through. Its hashes are for the unmodified upstream source: a recipe that
patches the source needs its own, and can ignore `source`.

Locking source downloads all of a provider's Go modules, so hashes already in
`pulumi-lock.json` are kept while the version is the same. `--check` only makes
sure they are there; add `--refresh-source` to recompute them.

`providers.<name>.from` in Nix overrides `Pulumi.yaml`, and `sourcePreference`
sets the default for providers that neither mentions.

A recipe is only used when its provider comes from source, so a shared set can
be passed whole: `providers = lib.mapAttrs (_: recipe: { inherit recipe; }) recipes;`.

Source builds can be slow. A binary cache (Attic, Cachix, ...) needs no setting
here: Nix substitutes a build whose store path is already cached. For that to
hit, build recipes with the same nixpkgs revision that filled the cache.

## Library API (`pulumi2nix.lib`)

| Function | Purpose |
| --- | --- |
| `mkPulumiEnv { pkgs, lockFile, pythonEnv?, pulumi?, languageHosts?, sourcePreference?, providers?, extraResourcePlugins?, name? }` | lock file → wrapped `pulumi` executable |
| `fetchPlugin { pkgs, name, version, hash, target?, baseURL? }` | one plugin release tarball as a fixed-output derivation |
| `mkPluginStore { pkgs, resourcePlugins, languageHosts }` | synthesize the `~/.pulumi/plugins` layout as a linkFarm |
| `loadLock lockFile` | parse/validate a `pulumi-lock.json` |
| `systemToTarget` | Nix system double → Pulumi release target name |

## Notes & gotchas learned the hard way

- **Plugin dirs must be real directories.** Pulumi's plugin scanner uses
  `DirEntry.IsDir()`, which is false for symlinks — so the wrapper creates
  real dirs and symlinks their *contents* into place.
- **Official `*_checksums.txt` release assets are often SHA1**, not SHA256
  (e.g. pulumi-random). The lock tool uses them only when they're sha256 and
  otherwise downloads and hashes the tarballs itself.
- **`PULUMI_HOME` must stay writable** (credentials, local backend state), so
  it is never pointed into the Nix store.

## Status / roadmap

Phase 1 (uv.lock → pure plugins, working E2E) is done; see [PLAN.md](PLAN.md)
for the roadmap, including a central static hash index flake
(`pulumi-nix-index`) and other language frontends.
