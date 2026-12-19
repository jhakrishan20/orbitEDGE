"""Service config loading (BRIEF §13).

Each service has a YAML file under config/services/<name>.yaml. The file holds a base
config plus optional profile overlays:

    foo: 1
    bar: 2
    profiles:
      dev:    {bar: 20}
      jetson: {bar: 200}

`load_service_config("name", "dev")` returns the base merged with the chosen profile.

Note: per-service schema validation ("unknown keys are errors", BRIEF §13) is added per
service as it gains real config in later milestones. M0 only needs the overlay merge and
the supervisor's service list.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml


def repo_root() -> Path:
    """Repo root: OE_REPO_ROOT if set, else walk up from this file to find pyproject.toml."""
    env = os.environ.get("OE_REPO_ROOT")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    return Path.cwd()


def config_dir() -> Path:
    env = os.environ.get("OE_CONFIG_DIR")
    return Path(env) if env else repo_root() / "config"


def load_yaml(path: str | os.PathLike[str]) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"config {path} must be a mapping at the top level")
    return data


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, val in overlay.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def apply_profile(raw: dict[str, Any], profile: str) -> dict[str, Any]:
    profiles = raw.get("profiles", {}) or {}
    base = {k: v for k, v in raw.items() if k != "profiles"}
    overlay = profiles.get(profile, {}) or {}
    return _deep_merge(base, overlay)


def load_service_config(name: str, profile: str = "dev") -> dict[str, Any]:
    path = config_dir() / "services" / f"{name}.yaml"
    return apply_profile(load_yaml(path), profile)
