# Decide where one locked provider plugin comes from, and return its plugin
# directory. The lock always fixes the version; `settings` only picks the
# origin:
#
#   from = "release"   the official release tarball, by the hash in the lock
#   from = "source"    settings.recipe { version; }, e.g. a from-source build
#   from = "nix"       settings.package, as given (implied by setting it)
#
# There is deliberately no fallback between them: someone who asked for a
# source build must never silently get an upstream binary.
{ lib, fetchPlugin }:
{ pkgs
, target
, name
, plugin               # the lock's plugins.<name> entry
, settings             # the caller's providers.<name>
, sourcePreference     # `from` for providers that don't set one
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

  recipe = settings.recipe or (throw (
    "pulumi2nix: provider '${name}' is set to build from source but has no "
    + "recipe; set providers.${name}.recipe, or providers.${name}.from = \"release\""
  ));

  package = settings.package or (throw (
    "pulumi2nix: provider '${name}' is set to come from Nix but has no "
    + "package; set providers.${name}.package"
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

  from = settings.from or (if settings ? package then "nix" else sourcePreference);

  unknown = lib.attrNames (removeAttrs settings [ "from" "recipe" "package" ]);
in
if unknown != [ ] then
  throw "pulumi2nix: unknown setting(s) in providers.${name}: ${toString unknown}"
else if settings ? package && from != "nix" then
  throw "pulumi2nix: providers.${name} sets `package`, so `from` can only be \"nix\""
else if from == "release" then release
else if from == "source" then fromPackage (recipe { inherit version; })
else if from == "nix" then fromPackage package
else
  throw
    ("pulumi2nix: provider '${name}' must come from \"release\", "
      + "\"source\" or \"nix\", not ${lib.generators.toPretty { multiline = false; } from}")
