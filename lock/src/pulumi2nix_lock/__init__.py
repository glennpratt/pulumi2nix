"""pulumi2nix-lock: derive Nix-consumable Pulumi plugin hashes from uv.lock.

Reads uv.lock, finds Pulumi provider SDK packages, downloads their wheels
(verified against the sha256 already pinned in uv.lock), reads the embedded
pulumi-plugin.json to learn the authoritative plugin name/version/server,
then resolves per-platform SRI hashes for the plugin binary tarballs —
preferring the official ``*_checksums.txt`` release asset, falling back to
downloading and hashing the tarballs directly.

Providers that Pulumi.yaml sets to build from source get source hashes
instead (see source.py), and those set to come from Nix get none.

Output: pulumi-lock.json, consumed by the pulumi2nix Nix library.

Stdlib only apart from PyYAML, on purpose.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .settings import SettingsError, find_project_file, load_origins
from .source import SourceError, github_repo, resolve_source

LOCK_FORMAT_VERSION = 1

DEFAULT_PLATFORMS = [
    "linux-amd64",
    "linux-arm64",
    "darwin-amd64",
    "darwin-arm64",
]

USER_AGENT = "pulumi2nix-lock/0.1 (+https://github.com/glennpratt/pulumi2nix)"

# Public hash index (hash-only entries; URLs are always derived locally, so
# a corrupted index can at worst fail a build, never substitute code).
DEFAULT_INDEX = "https://raw.githubusercontent.com/glennpratt/pulumi-nix-index/main"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req) as resp:
        return resp.read()


def sha256_sri(digest_hex: str) -> str:
    return "sha256-" + base64.b64encode(bytes.fromhex(digest_hex)).decode()


def sha256_of_url(url: str) -> str:
    """Stream a URL through sha256 without buffering it in memory or on disk."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    with urllib.request.urlopen(req) as resp:
        while chunk := resp.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def asset_exists(url: str) -> bool:
    """Does the asset actually exist? Checksums files can list assets that
    were never uploaded (observed on pulumi-kubernetes v2.x: sha256 checksums
    enumerate linux-arm64 while the release has no such asset), so a
    checksums entry alone is not proof of existence.

    Only a 404 means absent; any other HTTP error is raised, since it says
    nothing about the asset.
    """
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT}, method="HEAD"
    )
    try:
        with urllib.request.urlopen(req):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


@dataclass
class CliSpec:
    """The official pulumi/pulumi CLI release matching the `pulumi` SDK
    version in uv.lock. Its tarball bundles the CLI and every language host
    (pulumi-language-python etc.); binaries next to the CLI are discovered
    without warnings, so pinning it keeps SDK, CLI, and language host in
    exact lockstep."""

    version: str
    hashes: dict[str, str] = field(default_factory=dict)  # platform -> SRI

    @property
    def base_url(self) -> str:
        return f"https://github.com/pulumi/pulumi/releases/download/v{self.version}"

    def asset_name(self, platform: str) -> str:
        # CLI release assets use x64 where provider releases use amd64.
        return f"pulumi-v{self.version}-{platform.replace('amd64', 'x64')}.tar.gz"

    @property
    def checksums_url(self) -> str:
        return f"{self.base_url}/pulumi-{self.version}-checksums.txt"


@dataclass
class PluginSpec:
    """A resource plugin required by a Python package in uv.lock."""

    python_package: str
    python_version: str
    name: str  # plugin name from pulumi-plugin.json
    version: str  # plugin version from pulumi-plugin.json
    server: str | None = None  # optional download server override
    hashes: dict[str, str] = field(default_factory=dict)  # platform -> SRI
    origin: str | None = None  # `from` in Pulumi.yaml; None if not set there
    source: dict | None = None  # repo and hashes to build from source

    @property
    def base_url(self) -> str:
        """Base URL under which pulumi-resource-<name>-v<ver>-<target>.tar.gz lives."""
        if self.server:
            server = self.server
            # Pulumi convention: github://api.github.com/<org>[/<repo>]
            m = re.match(r"github://api\.github\.com/([^/]+)(?:/([^/]+))?$", server)
            if m:
                org = m.group(1)
                repo = m.group(2) or f"pulumi-{self.name}"
                return (
                    f"https://github.com/{org}/{repo}"
                    f"/releases/download/v{self.version}"
                )
            return server.rstrip("/")
        return (
            f"https://github.com/pulumi/pulumi-{self.name}"
            f"/releases/download/v{self.version}"
        )

    def asset_name(self, platform: str) -> str:
        return f"pulumi-resource-{self.name}-v{self.version}-{platform}.tar.gz"

    @property
    def checksums_url(self) -> str:
        return f"{self.base_url}/pulumi-{self.name}_{self.version}_checksums.txt"


def parse_uv_lock(path: Path) -> list[dict]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    return data.get("package", [])


def candidate_packages(packages: list[dict]) -> list[dict]:
    """Packages that might ship a Pulumi resource plugin requirement."""
    out = []
    for pkg in packages:
        name = pkg.get("name", "")
        if name == "pulumi" or not name.startswith("pulumi-"):
            continue
        out.append(pkg)
    return out


def pick_wheel(pkg: dict) -> dict | None:
    """Pulumi provider SDKs publish a single py3-none-any wheel."""
    wheels = pkg.get("wheels", [])
    for wheel in wheels:
        if "py3-none-any" in wheel.get("url", ""):
            return wheel
    return wheels[0] if wheels else None


def read_plugin_json_from_wheel(wheel_path: Path) -> dict | None:
    with zipfile.ZipFile(wheel_path) as zf:
        for info in zf.namelist():
            if info.endswith("pulumi-plugin.json"):
                return json.loads(zf.read(info))
    return None


def fetch_wheel(wheel: dict, dest_dir: Path) -> Path:
    url = wheel["url"]
    expected = wheel.get("hash", "")
    filename = url.rsplit("/", 1)[-1]
    dest = dest_dir / filename
    data = http_get(url)
    digest = hashlib.sha256(data).hexdigest()
    if expected:
        algo, _, hexpart = expected.partition(":")
        if algo != "sha256" or digest != hexpart:
            raise RuntimeError(
                f"hash mismatch for {url}: uv.lock says {expected}, got sha256:{digest}"
            )
    dest.write_bytes(data)
    return dest


def resolve_plugin_specs(
    packages: list[dict], workdir: Path
) -> list[PluginSpec]:
    specs = []
    for pkg in candidate_packages(packages):
        name = pkg["name"]
        wheel = pick_wheel(pkg)
        if wheel is None:
            log(f"  {name}: no wheel in uv.lock, skipping")
            continue
        log(f"  {name}=={pkg['version']}: inspecting wheel")
        wheel_path = fetch_wheel(wheel, workdir)
        meta = read_plugin_json_from_wheel(wheel_path)
        if meta is None:
            log(f"  {name}: no pulumi-plugin.json (not a provider SDK), skipping")
            continue
        if not meta.get("resource", False):
            log(f"  {name}: pulumi-plugin.json has resource=false, skipping")
            continue
        specs.append(
            PluginSpec(
                python_package=name,
                python_version=pkg["version"],
                name=meta["name"],
                version=meta["version"],
                server=meta.get("server"),
            )
        )
    return specs


def parse_checksums_txt(text: str) -> dict[str, str]:
    """Parse 'sha256hex  filename' lines into filename -> hex.

    Only sha256 (64 hex chars) entries are usable: many providers publish
    SHA1 checksums (e.g. pulumi-random), which Nix fetchurl cannot consume —
    those parse to an empty dict and we fall back to hashing tarballs.
    """
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            filename = parts[1].lstrip("*")
            filename = filename.removeprefix("./")
            out[filename] = parts[0].lower()
    return out


def resolve_hashes(spec: PluginSpec | CliSpec, platforms: list[str]) -> None:
    label = getattr(spec, "name", "cli")
    checksums: dict[str, str] = {}
    try:
        checksums = parse_checksums_txt(
            http_get(spec.checksums_url).decode()
        )
    except (urllib.error.URLError, urllib.error.HTTPError):
        pass
    if checksums:
        log(f"  {label}: using published sha256 checksums file")
    else:
        log(f"  {label}: no usable sha256 checksums, hashing tarballs directly")

    for platform in platforms:
        asset = spec.asset_name(platform)
        url = f"{spec.base_url}/{asset}"
        if asset in checksums:
            try:
                if asset_exists(url):
                    spec.hashes[platform] = sha256_sri(checksums[asset])
                else:
                    log(f"  {label}: WARNING: {asset} is in the checksums file "
                        "but was never uploaded (HTTP 404), skipping platform")
                continue
            except urllib.error.HTTPError as e:
                # Inconclusive (throttled, or a server without HEAD support):
                # let the download below settle it.
                log(f"  {label}: HEAD {url} -> HTTP {e.code}, "
                    "falling back to download")
        log(f"  {label}: downloading {asset}")
        try:
            data = http_get(url)
        except urllib.error.HTTPError as e:
            log(f"  {label}: WARNING: {url} -> HTTP {e.code}, skipping platform")
            continue
        spec.hashes[platform] = sha256_sri(hashlib.sha256(data).hexdigest())


def index_hashes(index: str, spec: PluginSpec, platforms: list[str]) -> dict[str, str]:
    """Look up a plugin's hashes in a pulumi-nix-index (local path or URL).

    Only applies to providers hosted under the official github.com/pulumi
    naming convention (the index derives URLs the same way); plugins with a
    `server` override always take the slow path. Returns whatever subset of
    platforms the index knows (null entries — assets absent upstream — are
    excluded). The index stores hashes only; URLs are still derived locally,
    so a corrupted index can at worst fail a build, never substitute code.
    """
    if spec.server:
        return {}
    shard_ref = f"index/{spec.name}.json"
    try:
        if index.startswith(("http://", "https://")):
            raw = http_get(f"{index.rstrip('/')}/{shard_ref}")
        else:
            raw = (Path(index) / shard_ref).read_bytes()
        shard = json.loads(raw)
    except (OSError, urllib.error.URLError, urllib.error.HTTPError, ValueError):
        return {}
    hashes = shard.get("entries", {}).get(spec.version, {}).get("hashes", {})
    return {p: h for p, h in hashes.items() if p in platforms and h is not None}


def apply_origins(specs: list[PluginSpec], origins: dict[str, str]) -> None:
    unknown = sorted(set(origins) - {spec.name for spec in specs})
    if unknown:
        raise SettingsError("pulumi2nix.providers names providers that aren't in "
                            f"uv.lock: {', '.join(unknown)}")
    for spec in specs:
        spec.origin = origins.get(spec.name)


def locked_source(existing: dict | None, spec: PluginSpec) -> dict | None:
    """The output file's source section for this exact repo and version.

    Reused because recomputing it means downloading every Go dependency, and
    a release's source doesn't change.
    """
    try:
        source = existing["plugins"][spec.name]["source"]
        locked = (source["owner"], source["repo"], source["rev"])
        complete = {"hash", "vendorHash", "fetchSubmodules"} <= set(source)
    except (KeyError, TypeError):
        return None
    wanted = (*github_repo(spec.base_url), f"v{spec.version}")
    return source if complete and locked == wanted else None


def read_existing_lock(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def resolve_cli_spec(packages: list[dict]) -> CliSpec | None:
    for pkg in packages:
        if pkg.get("name") == "pulumi":
            return CliSpec(version=pkg["version"])
    return None


def build_lock(specs: list[PluginSpec], cli: CliSpec | None) -> dict:
    plugins = {}
    for spec in sorted(specs, key=lambda s: s.name):
        plugins[spec.name] = {
            "version": spec.version,
            "pythonPackage": spec.python_package,
            "baseURL": spec.base_url,
            "hashes": dict(sorted(spec.hashes.items())),
        }
        if spec.origin is not None:
            plugins[spec.name]["from"] = spec.origin
        if spec.source is not None:
            plugins[spec.name]["source"] = spec.source
    lock: dict = {"version": LOCK_FORMAT_VERSION, "plugins": plugins}
    if cli is not None:
        lock["cli"] = {
            "version": cli.version,
            "baseURL": cli.base_url,
            "hashes": dict(sorted(cli.hashes.items())),
        }
    return lock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pulumi2nix-lock", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--uv-lock",
        type=Path,
        default=Path("uv.lock"),
        help="path to uv.lock (default: ./uv.lock)",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=Path("pulumi-lock.json"),
        help="output path (default: ./pulumi-lock.json)",
    )
    parser.add_argument(
        "--platform",
        action="append",
        dest="platforms",
        metavar="TARGET",
        help=f"platform target(s) to lock (default: {' '.join(DEFAULT_PLATFORMS)})",
    )
    parser.add_argument(
        "--index",
        metavar="PATH_OR_URL",
        default=DEFAULT_INDEX,
        help="pulumi-nix-index to consult before hashing tarballs "
             "(repo root as a local path or raw URL); misses fall back to "
             f"downloading and hashing (default: {DEFAULT_INDEX})",
    )
    parser.add_argument(
        "--no-index",
        action="store_const",
        const=None,
        dest="index",
        help="skip the index; always download and hash directly",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="don't write anything; exit 1 with a diff if the existing "
             "output file is missing or out of date with uv.lock (for CI)",
    )
    parser.add_argument(
        "--refresh-source",
        action="store_true",
        help="recompute source hashes even if the output file already has "
             "them for the locked version",
    )
    args = parser.parse_args(argv)
    try:
        return run(parser, args)
    except (SettingsError, SourceError) as e:
        log(f"error: {e}")
        return 2


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if not args.uv_lock.exists():
        parser.error(f"{args.uv_lock} not found")

    platforms = args.platforms or DEFAULT_PLATFORMS
    packages = parse_uv_lock(args.uv_lock)
    log(f"Scanning {args.uv_lock} ({len(packages)} packages)")

    with tempfile.TemporaryDirectory(prefix="pulumi2nix-lock-") as tmp:
        specs = resolve_plugin_specs(packages, Path(tmp))

    if not specs:
        log("No Pulumi resource plugins found in uv.lock")

    project_file = find_project_file(args.uv_lock.parent)
    if project_file:
        apply_origins(specs, load_origins(project_file))
    else:
        log(f"No Pulumi.yaml next to {args.uv_lock}; "
            "every provider uses its official release")

    existing_lock = read_existing_lock(args.output)
    for spec in specs:
        if spec.origin == "nix":
            log(f"{spec.name} v{spec.version} comes from Nix, nothing to hash")
            continue
        if spec.origin == "source":
            log(f"Resolving source of {spec.name} v{spec.version}")
            if not args.refresh_source:
                spec.source = locked_source(existing_lock, spec)
            if spec.source:
                log(f"  {spec.name}: keeping the source hashes in {args.output}")
            elif args.check and not args.refresh_source:
                log(f"{args.output} has no source hashes for {spec.name} "
                    f"v{spec.version}; run pulumi2nix-lock to add them")
                return 1
            else:
                spec.source = resolve_source(spec.base_url, spec.version, USER_AGENT)
            continue
        log(f"Resolving hashes for {spec.name} v{spec.version}")
        if args.index:
            spec.hashes.update(index_hashes(args.index, spec, platforms))
            missing = [p for p in platforms if p not in spec.hashes]
            if not missing:
                log(f"  {spec.name}: all platforms served by index")
                continue
            log(f"  {spec.name}: index missing {' '.join(missing)}, resolving directly")
        resolve_hashes(spec, [p for p in platforms if p not in spec.hashes])

    cli = resolve_cli_spec(packages)
    if cli is not None:
        log(f"Resolving hashes for pulumi CLI v{cli.version}")
        resolve_hashes(cli, platforms)
    else:
        log("No `pulumi` SDK in uv.lock; omitting cli section")

    lock = build_lock(specs, cli)
    serialized = json.dumps(lock, indent=2) + "\n"

    if args.check:
        existing = args.output.read_text() if args.output.exists() else None
        if existing == serialized:
            log(f"{args.output} is up to date")
            return 0
        if existing is None:
            log(f"{args.output} does not exist; run pulumi2nix-lock to create it")
            return 1
        import difflib

        sys.stderr.writelines(difflib.unified_diff(
            existing.splitlines(keepends=True),
            serialized.splitlines(keepends=True),
            fromfile=str(args.output),
            tofile=f"{args.output} (regenerated from {args.uv_lock})",
        ))
        log(f"{args.output} is out of date; run pulumi2nix-lock to refresh it")
        return 1

    args.output.write_text(serialized)
    log(f"Wrote {args.output} ({len(specs)} plugins)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
