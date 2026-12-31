# mkPulumiEnv's choice of provider origin (sourcePreference and
# providers.<name>), on fake providers so nothing is downloaded or compiled.
{ lib, pkgs, pulumi2nix }:
let
  target = pulumi2nix.systemToTarget.${pkgs.stdenv.hostPlatform.system};

  mkLock = extra: builtins.toFile "pulumi-lock.json" (builtins.toJSON {
    version = 1;
    plugins = lib.recursiveUpdate
      (lib.genAttrs [ "aaa" "bbb" ] (name: {
        version = "1.2.3";
        baseURL = "https://example.invalid/${name}";
        hashes.${target} = lib.fakeHash;
      }))
      extra;
  });
  lockFile = mkLock { };
  sourceLock = mkLock {
    aaa = { from = "source"; source.hash = "the-locked-hash"; };
  };

  build = { name, version, bin ? "pulumi-resource-${name}" }:
    pkgs.runCommandLocal "fake-${name}-${version}" { inherit version; } ''
      mkdir -p $out/bin
      echo "${name} from source" > $out/bin/${bin}
      chmod +x $out/bin/${bin}
    '';

  # Covers a provider the lock doesn't have, as a shared recipe set would.
  recipes = lib.genAttrs [ "aaa" "bbb" "ccc" ] (name: {
    recipe = { version, ... }: build { inherit name version; };
  });
  withRecipes = lib.recursiveUpdate recipes;

  pluginsOf = args:
    lib.listToAttrs (map (p: lib.nameValuePair p.name p.drv)
      (env args).resourcePlugins);
  env = args: pulumi2nix.mkPulumiEnv ({ inherit pkgs lockFile; } // args);

  released = name: pulumi2nix.fetchPlugin {
    inherit pkgs name;
    version = "1.2.3";
    hash = lib.fakeHash;
    baseURL = "https://example.invalid/${name}";
  };

  same = a: b: a.drvPath == b.drvPath;
  fails = args: !(builtins.tryEval (env args).pluginStore.drvPath).success;

  default = pluginsOf { };
  source = pluginsOf { sourcePreference = "source"; providers = recipes; };
  mixed = pluginsOf { providers = withRecipes { aaa.from = "source"; }; };
  optOut = pluginsOf { sourcePreference = "source"; providers = withRecipes { bbb.from = "release"; }; };
  given = pluginsOf { providers.aaa.package = build { name = "aaa"; version = "1.2.3"; }; };

  # What a recipe is given, by way of the package it returns.
  usesSource.aaa.recipe = { version, source }:
    (build { name = "aaa"; inherit version; }).overrideAttrs { inherit (source) hash; };

  cases = {
    "the lock's from is followed" = same source.aaa
      (pluginsOf { lockFile = sourceLock; providers = recipes; }).aaa;
    "the lock's from wins over sourcePreference" =
      same (released "aaa") (pluginsOf {
        lockFile = mkLock { aaa.from = "release"; };
        sourcePreference = "source";
        providers = recipes;
      }).aaa;
    "providers wins over the lock's from" =
      same (released "aaa") (pluginsOf {
        lockFile = sourceLock;
        providers.aaa.from = "release";
      }).aaa;
    "a package wins over the lock's from" = same given.aaa (pluginsOf {
      lockFile = sourceLock;
      providers.aaa.package = build { name = "aaa"; version = "1.2.3"; };
    }).aaa;
    "a recipe gets the lock's source" =
      !same source.aaa (pluginsOf { lockFile = sourceLock; providers = usesSource; }).aaa;
    "a recipe using source fails without it in the lock" =
      fails { providers = lib.recursiveUpdate usesSource { aaa.from = "source"; }; };
    "from nix in the lock without a package fails" =
      fails { lockFile = mkLock { aaa.from = "nix"; }; };
    "default is the release binary" =
      same default.aaa (released "aaa") && same default.bbb (released "bbb");
    "sourcePreference applies to every provider" =
      !same source.aaa (released "aaa") && !same source.bbb (released "bbb");
    "a recipe alone doesn't change the origin" =
      same (pluginsOf { providers = recipes; }).aaa (released "aaa");
    "providers overrides one provider" =
      same mixed.aaa source.aaa && same mixed.bbb (released "bbb");
    "providers can opt out of source" =
      same optOut.aaa source.aaa && same optOut.bbb (released "bbb");
    "a package is used as given" = same given.aaa source.aaa;
    "source without a recipe fails" = fails { providers.aaa.from = "source"; };
    "a package of another version fails" =
      fails { providers.aaa.package = build { name = "aaa"; version = "9.9.9"; }; };
    "a provider missing from the lock fails" =
      fails { providers.typo.from = "release"; };
    "an unknown origin fails" = fails { providers.aaa.from = "sdist"; };
    "an unknown setting fails" = fails { providers.aaa.form = "release"; };
    "from nix takes the package" = same given.aaa (pluginsOf {
      providers.aaa = { from = "nix"; package = build { name = "aaa"; version = "1.2.3"; }; };
    }).aaa;
    "from nix without a package fails" = fails { providers.aaa.from = "nix"; };
    "a package with another origin fails" = fails {
      providers.aaa = { from = "source"; package = build { name = "aaa"; version = "1.2.3"; }; };
    };
  };
  failed = lib.attrNames (lib.filterAttrs (_: ok: !ok) cases);

  misnamed = (pluginsOf {
    providers.aaa.package = build { name = "aaa"; version = "1.2.3"; bin = "wrong-name"; };
  }).aaa;
in
assert lib.assertMsg (failed == [ ])
  "provider-sources: ${lib.concatStringsSep "; " failed}";
pkgs.runCommandLocal "pulumi2nix-provider-sources"
{ misnamed = pkgs.testers.testBuildFailure misnamed; } ''
  # The plugin directory has the binary at its top level, as Pulumi expects.
  grep -q "aaa from source" ${source.aaa}/pulumi-resource-aaa
  test -x ${source.aaa}/pulumi-resource-aaa

  grep -q "no executable pulumi-resource-aaa" "$misnamed/testBuildFailure.log"
  touch $out
''
