"""Per-provider settings from the `pulumi2nix` key of Pulumi.yaml.

    pulumi2nix:
      providers:
        random:
          from: source   # release (default) | source | nix

Pulumi.yaml rather than pyproject.toml because every Pulumi project has one,
whatever its language; Pulumi's schema allows extra top-level keys.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ORIGINS = ("release", "source", "nix")


class SettingsError(Exception):
    pass


def _mapping(value: object, where: str, allowed: set[str] | None = None) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SettingsError(f"{where} must be a mapping")
    if allowed is not None and (unknown := set(value) - allowed):
        names = ", ".join(sorted(map(str, unknown)))
        raise SettingsError(f"unknown setting(s) in {where}: {names}")
    return value


def find_project_file(directory: Path) -> Path | None:
    for name in ("Pulumi.yaml", "Pulumi.yml"):
        if (directory / name).exists():
            return directory / name
    return None


def load_origins(project_file: Path) -> dict[str, str]:
    """Provider name -> where it comes from, for providers that say so."""
    try:
        project = yaml.safe_load(project_file.read_text())
    except yaml.YAMLError as e:
        raise SettingsError(f"{project_file} is not valid YAML: {e}") from e

    settings = _mapping(_mapping(project, str(project_file)).get("pulumi2nix"),
                        "pulumi2nix", {"providers"})
    origins = {}
    for name, provider in _mapping(settings.get("providers"),
                                   "pulumi2nix.providers").items():
        where = f"pulumi2nix.providers.{name}"
        provider = _mapping(provider, where, {"from"})
        if "from" not in provider:
            continue
        origin = provider["from"]
        if origin not in ORIGINS:
            raise SettingsError(
                f"{where}.from must be one of {', '.join(ORIGINS)}, not {origin!r}")
        origins[name] = origin
    return origins
