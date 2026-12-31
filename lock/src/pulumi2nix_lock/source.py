"""Hashes for building a provider from source: its repo and its Go modules.

These are the two fixed-output fetches of a nixpkgs buildGoModule package:
`hash` is what fetchFromGitHub expects and `vendorHash` what buildGoModule
expects, both for the unmodified upstream source. A recipe that patches the
source or uses another Go module layout needs hashes of its own.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

# Set by the Nix package to a pinned nixpkgs' Go, so that only people who lock
# source hashes ever download it. Unset outside Nix: `go` from PATH is used.
GO_INSTALLABLE_VAR = "PULUMI2NIX_GO"


class SourceError(Exception):
    pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# --- NAR hashing ------------------------------------------------------------


def _nar_string(update: Callable[[bytes], object], data: bytes) -> None:
    update(len(data).to_bytes(8, "little"))
    update(data)
    update(b"\0" * (-len(data) % 8))


def _nar_node(update: Callable[[bytes], object], path: Path) -> None:
    def put(*strings: bytes) -> None:
        for s in strings:
            _nar_string(update, s)

    info = path.lstat()
    put(b"(", b"type")
    if stat.S_ISLNK(info.st_mode):
        put(b"symlink", b"target", os.fsencode(os.readlink(path)))
    elif stat.S_ISDIR(info.st_mode):
        put(b"directory")
        for name in sorted(os.fsencode(e) for e in os.listdir(path)):
            put(b"entry", b"(", b"name", name, b"node")
            _nar_node(update, path / os.fsdecode(name))
            put(b")")
    else:
        put(b"regular")
        if info.st_mode & stat.S_IXUSR:
            put(b"executable", b"")
        put(b"contents", path.read_bytes())
    put(b")")


def nar_hash(path: Path) -> str:
    """SRI hash of a file tree, as `nix hash path` computes it."""
    digest = hashlib.sha256()
    _nar_string(digest.update, b"nix-archive-1")
    _nar_node(digest.update, path)
    return "sha256-" + base64.b64encode(digest.digest()).decode()


# --- fetching ---------------------------------------------------------------


def github_repo(base_url: str) -> tuple[str, str]:
    """Owner and repo behind a GitHub release download URL."""
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/releases/download/", base_url)
    if not m:
        raise SourceError(f"can't tell which repo {base_url} is built from; "
                          "only GitHub releases can be locked from source")
    return m.group(1), m.group(2)


def _run(cmd: list[str], **kwargs) -> str:
    try:
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, **kwargs).stdout
    except FileNotFoundError as e:
        raise SourceError(f"`{cmd[0]}` is needed to lock source hashes") from e
    except subprocess.CalledProcessError as e:
        raise SourceError(f"`{' '.join(cmd)}` failed:\n{e.stderr.strip()}") from e


def fetch_archive(owner: str, repo: str, rev: str, dest: Path, user_agent: str) -> Path:
    """Unpack GitHub's source archive, like fetchFromGitHub does."""
    url = f"https://github.com/{owner}/{repo}/archive/{rev}.tar.gz"
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    dest.mkdir()
    try:
        with urllib.request.urlopen(req) as resp, \
                tarfile.open(fileobj=resp, mode="r|gz") as tar:
            tar.extractall(dest, filter="data")
    except (OSError, tarfile.TarError) as e:
        raise SourceError(f"couldn't fetch {url}: {e}") from e
    (root,) = dest.iterdir()
    return root


def fetch_git(owner: str, repo: str, rev: str, dest: Path) -> Path:
    """Clone with submodules, like fetchFromGitHub's fetchSubmodules does."""
    _run(["git", "-c", "core.autocrlf=false", "-c", "advice.detachedHead=false",
          "clone", "--quiet", "--depth=1", "--branch", rev,
          "--recurse-submodules", "--shallow-submodules",
          f"https://github.com/{owner}/{repo}.git", str(dest)],
         env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0"})
    for git in list(dest.rglob(".git")):
        shutil.rmtree(git) if git.is_dir() and not git.is_symlink() else git.unlink()
    return dest


# --- Go modules -------------------------------------------------------------


def find_go_module(tree: Path) -> Path:
    for candidate in (tree / "provider", tree):
        if (candidate / "go.mod").exists():
            return candidate
    raise SourceError("no go.mod in provider/ or the repo root; "
                      "only Go providers can be locked from source")


def needs_submodules(tree: Path) -> bool:
    """Does the Go module use code that GitHub's archive leaves out?

    Archives have an empty directory where a submodule goes. That only matters
    when go.mod replaces a module with one of those directories, as bridged
    providers do with `../upstream`.
    """
    if not (tree / ".gitmodules").exists():
        return False
    module = find_go_module(tree)
    replaced = re.findall(r"^[^\n/]*\S[^\n]*?=>[ \t]+(\.{1,2}/\S+)",
                          re.sub(r"//.*", "", (module / "go.mod").read_text()),
                          re.MULTILINE)
    return any(not (module / path / "go.mod").exists() for path in replaced)


def go_binary() -> str:
    installable = os.environ.get(GO_INSTALLABLE_VAR)
    if not installable:
        return "go"
    out = _run(["nix", "--extra-experimental-features", "nix-command flakes",
                "build", "--no-link", "--print-out-paths", installable])
    return f"{out.split()[0]}/bin/go"


def vendor_hash(module: Path, go: str) -> str | None:
    """buildGoModule's vendorHash; None when there is nothing to fetch."""
    vendor = module / "vendor"
    if vendor.exists():
        return None  # dependencies are committed
    env = {k: v for k, v in os.environ.items() if k not in ("GOFLAGS", "GOWORK")}
    # "auto" lets Go fetch (and verify) the newer release a go.mod asks for,
    # so locking doesn't depend on how recent the pinned nixpkgs is. The build
    # still uses the recipe's Go, which then has to be new enough.
    _run([go, "mod", "vendor"], cwd=module,
         env={**env, "GO111MODULE": "on", "GOTOOLCHAIN": "auto"})
    return nar_hash(vendor) if vendor.exists() else None


def resolve_source(base_url: str, version: str, user_agent: str) -> dict:
    """The lock's `source` section, named after fetchFromGitHub's and
    buildGoModule's arguments so a recipe can pass it straight through."""
    owner, repo = github_repo(base_url)
    rev = f"v{version}"
    with tempfile.TemporaryDirectory(prefix="pulumi2nix-source-") as tmp:
        log(f"  {repo}: fetching source {rev}")
        tree = fetch_archive(owner, repo, rev, Path(tmp) / "archive", user_agent)
        submodules = needs_submodules(tree)
        if submodules:
            log(f"  {repo}: go.mod uses a git submodule, cloning with submodules")
            tree = fetch_git(owner, repo, rev, Path(tmp) / "clone")
        source_hash = nar_hash(tree)  # before vendoring adds files to it
        log(f"  {repo}: fetching Go modules (this can take a while)")
        vendored = vendor_hash(find_go_module(tree), go_binary())
    return {
        "owner": owner,
        "repo": repo,
        "rev": rev,
        "fetchSubmodules": submodules,
        "hash": source_hash,
        "vendorHash": vendored,
    }
