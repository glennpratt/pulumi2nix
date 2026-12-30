# Decide where one locked provider plugin comes from, and return its plugin
# directory. The lock always fixes the version; this only picks the origin:
#
#   "release"     the official release tarball, by the hash in the lock
#   "source"      recipes.<name> { version; }, e.g. a from-source build
#   a derivation  used as given
#
# There is deliberately no fallback between them: someone who asked for a
# source build must never silently get an upstream binary.
{ lib, fetchPlugin }:
{ pkgs
, target
, name
, plugin               # the lock's plugins.<name> entry
, choice
, recipes
}:
let
  inherit (plugin) version;

  release = fetchPlugin {
    inherit pkgs target name version;
    inherit (plugin) baseURL;
    hash = plugin.hashes.${target} or (throw (
      "pulumi2nix: no hash for plugin '${name}' v${version} on "
      + "${target}; re-run pulumi2nix-lock with --platform ${target}"
    ));
  };

  recipe = recipes.${name} or (throw (
    "pulumi2nix: provider '${name}' is set to build from source, but "
    + "`recipes` has no '${name}'; add one, or set providers.${name} = \"release\""
  ));

  # Packages put the binary in $out/bin; a plugin directory has it at the
  # top level. The SDK in uv.lock expects this exact plugin version.
  fromPackage = package:
    let found = lib.getVersion package; in
    if found != version then
      throw
        ("pulumi2nix: the package for provider '${name}' is version "
          + "'${found}', but the lock needs '${version}'")
    else
      pkgs.runCommandLocal "pulumi-resource-${name}-${version}-plugin" { } ''
        bin=${lib.getBin package}/bin
        if [ ! -x "$bin/pulumi-resource-${name}" ]; then
          echo "pulumi2nix: no executable pulumi-resource-${name} in $bin" >&2
          exit 1
        fi
        mkdir $out
        ln -s "$bin"/* $out/
      '';
in
if lib.isDerivation choice then fromPackage choice
else if choice == "release" then release
else if choice == "source" then fromPackage (recipe { inherit version; })
else
  throw
    ("pulumi2nix: provider '${name}' must be \"release\", \"source\", or a "
      + "derivation, not ${lib.generators.toPretty { multiline = false; } choice}")
