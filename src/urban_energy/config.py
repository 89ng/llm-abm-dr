"""Configuration loading and cwd-independent path resolution (acceptance E02).

Paths inside a config file are resolved in this order:
1. absolute paths are used as-is;
2. paths starting with ``@root/`` are resolved against the repository root;
3. other relative paths are resolved against the config file's directory.

The repository root is located by the URBAN_ENERGY_ROOT env var, else by
walking upward from this file (and then from the config path) looking for a
pyproject.toml containing ``name = "urban-energy"`` or a .git directory.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml


def resolve_repo_root() -> Path:
    env = os.environ.get("URBAN_ENERGY_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    start = Path(__file__).resolve()
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            try:
                text = (candidate / "pyproject.toml").read_text(encoding="utf-8")
            except OSError:
                continue
            if 'name = "urban-energy"' in text:
                return candidate
        if (candidate / ".git").exists() and (candidate / "src" / "urban_energy").is_dir():
            return candidate
    # fall back to package location: src/urban_energy/config.py -> repo root
    return start.parents[2]


def resolve_path(raw: str | os.PathLike, config_dir: Path | None = None,
                 root: Path | None = None) -> Path:
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p
    root = root or resolve_repo_root()
    s = str(raw)
    if s.startswith("@root/"):
        return (root / s[len("@root/"):]).resolve()
    base = config_dir or root
    return (base / p).resolve()


def load_config(path: str | os.PathLike) -> dict[str, Any]:
    path = Path(path).expanduser().resolve()
    with open(path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"config {path} did not parse to a mapping")
    cfg["__config_path__"] = str(path)
    cfg["__config_dir__"] = str(path.parent)
    cfg["__repo_root__"] = str(resolve_repo_root())
    return cfg


def cfg_path(cfg: dict[str, Any], key: str, default: str | None = None) -> Path | None:
    raw = cfg.get(key, default)
    if raw is None:
        return None
    return resolve_path(raw, Path(cfg["__config_dir__"]))
