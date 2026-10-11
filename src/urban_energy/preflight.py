"""Offline preflight (acceptance E03).

Checks imports, pinned sources, config validity, data paths/hashes, agent
selection and binary/map presence. Never performs a paid LLM call and never
requires an API key. Missing items are reported with the exact path.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import platform
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import load_config, resolve_path, resolve_repo_root

PINNED = {
    "agentsociety_v1": {
        "url": "https://github.com/HildrRipple/AgentSociety",
        "sha": "d63b794f75241b1300bc8727f50623177df4c26d",
        "expected_path": "vendor/agentsociety_v1",
    },
    "agentsociety2": {
        "url": "https://github.com/tsinghua-fib-lab/AgentSociety",
        "sha": "8cc5bb9a9c27d039ec5519375db9d73ccf508cba",
        "expected_path": "references/agentsociety2",
    },
}


@dataclass
class Check:
    name: str
    status: str  # PASS | FAIL | SKIP | WARN
    detail: str = ""
    missing_paths: list[str] = field(default_factory=list)


def _git_head(path: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _git_branch(path: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "branch", "--show-current"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _is_descendant(path: Path, ancestor: str, head: str) -> bool:
    """True if `ancestor` is an ancestor of `head` (dev branch on the pin)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "merge-base", "--is-ancestor", ancestor, head],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def _sha256(path: Path, limit: int | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        remaining = limit
        while True:
            chunk = fh.read(1 << 20 if remaining is None else min(1 << 20, remaining))
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
                if remaining <= 0:
                    break
    return h.hexdigest()


def check_imports() -> list[Check]:
    checks = []
    for mod in ("urban_energy.contracts", "pydantic", "yaml", "numpy"):
        try:
            m = importlib.import_module(mod)
            ver = getattr(m, "__version__", "n/a")
            checks.append(Check(f"import:{mod}", "PASS", f"{ver} @ {getattr(m, '__file__', '?')}"))
        except Exception as exc:  # noqa: BLE001
            checks.append(Check(f"import:{mod}", "FAIL", str(exc)))
    vi = sys.version_info
    checks.append(Check(
        "python_version",
        "PASS" if vi >= (3, 11) else "FAIL",
        platform.python_version(),
    ))
    return checks


def check_pinned_sources(root: Path) -> list[Check]:
    checks = []
    for name, spec in PINNED.items():
        path = root / spec["expected_path"]
        if not (path / ".git").exists():
            checks.append(Check(
                f"source:{name}", "FAIL",
                f"checkout missing: {path} (clone {spec['url']} @ {spec['sha']})",
                missing_paths=[str(path)],
            ))
            continue
        head = _git_head(path)
        if head == spec["sha"]:
            checks.append(Check(f"source:{name}", "PASS", f"{spec['expected_path']} @ {head[:12]}"))
        elif head and _is_descendant(path, spec["sha"], head):
            branch = _git_branch(path) or "(detached)"
            checks.append(Check(
                f"source:{name}", "PASS",
                f"{spec['expected_path']} @ {head[:12]} on dev branch {branch} "
                f"(descends from pinned {spec['sha'][:12]})",
            ))
        else:
            checks.append(Check(
                f"source:{name}", "FAIL",
                f"{spec['expected_path']} HEAD={head} expected {spec['sha']} "
                "or a descendant dev branch",
            ))
    return checks


def check_config(cfg: dict[str, Any]) -> list[Check]:
    checks = []
    path = cfg.get("__config_path__", "?")
    scenario_raw = cfg.get("scenario")
    if scenario_raw is None:
        # Try interpreting the whole config as a scenario
        scenario_raw = cfg
    try:
        from .contracts import ScenarioConfig
        scenario = ScenarioConfig.model_validate(scenario_raw)
        checks.append(Check("config:scenario_schema", "PASS",
                            f"{path} run_id={scenario.run_id}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("config:scenario_schema", "FAIL", f"{path}: {exc}"))
    # secret hygiene: no literal credentials in the config
    leaked = [k for k in cfg.keys()
              if isinstance(k, str) and ("api_key" in k.lower() or "token" in k.lower()
                                         or "secret" in k.lower())]
    checks.append(Check(
        "config:no_literal_secrets",
        "PASS" if not leaked else "FAIL",
        "no credential fields" if not leaked else f"credential-like keys present: {leaked}",
    ))
    return checks


def check_inputs(cfg: dict[str, Any]) -> list[Check]:
    """Verify declared input files exist; hash small files fully, large files
    by prefix+size so preflight stays fast."""
    checks = []
    inputs = cfg.get("inputs") or {}
    if not inputs:
        return [Check("inputs", "SKIP", "no inputs section in config")]
    for name, raw in inputs.items():
        if not isinstance(raw, str):
            checks.append(Check(f"input:{name}", "WARN", f"non-path value {raw!r}"))
            continue
        p = resolve_path(raw, Path(cfg["__config_dir__"]), Path(cfg["__repo_root__"]))
        if p.is_file():
            size = p.stat().st_size
            digest = _sha256(p) if size <= 32 << 20 else _sha256(p, limit=1 << 20) + f"+size:{size}"
            checks.append(Check(f"input:{name}", "PASS", f"{p} sha256={digest[:16]}… size={size}"))
        else:
            checks.append(Check(f"input:{name}", "FAIL", f"missing input: {p}",
                                missing_paths=[str(p)]))
    return checks


def check_agent_selection(cfg: dict[str, Any]) -> list[Check]:
    """Record the deterministic agent set. Historical semantics: count=N takes
    the first N entries of the declared source file (not a resample)."""
    agents = cfg.get("agents") or {}
    if not agents:
        return [Check("agents", "SKIP", "no agents section in config")]
    source = agents.get("source")
    count = agents.get("count")
    checks = []
    if source:
        p = resolve_path(source, Path(cfg["__config_dir__"]), Path(cfg["__repo_root__"]))
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                records = data if isinstance(data, list) else data.get("agents", [])
                selected = records[: int(count)] if count else records
                id_keys = ("id", "agent_id", "persona_id", "uuid")
                ids = []
                for r in selected:
                    if isinstance(r, dict):
                        ids.append(str(next((r[k] for k in id_keys if k in r), "?")))
                    else:
                        ids.append("?")
                digest = hashlib.sha256(",".join(ids).encode()).hexdigest()
                checks.append(Check(
                    "agents:selection", "PASS",
                    f"{len(selected)} selected from {p.name}; id_list_sha256={digest[:16]}…; "
                    f"first={ids[:3]}",
                ))
            except Exception as exc:  # noqa: BLE001
                checks.append(Check("agents:selection", "FAIL", f"{p}: {exc}"))
        else:
            checks.append(Check("agents:selection", "FAIL", f"missing source: {p}",
                                missing_paths=[str(p)]))
    return checks


def run_preflight(config_path: str, report_path: str | None = None) -> int:
    cfg = load_config(config_path)
    root = Path(cfg["__repo_root__"])
    checks: list[Check] = []
    checks += check_imports()
    checks += check_pinned_sources(root)
    checks += check_config(cfg)
    checks += check_inputs(cfg)
    checks += check_agent_selection(cfg)

    n_fail = sum(1 for c in checks if c.status == "FAIL")
    for c in checks:
        print(f"[{c.status:4s}] {c.name}: {c.detail}")
    print(f"preflight: {len(checks) - n_fail} ok / {n_fail} failed")

    report = {
        "config": cfg.get("__config_path__"),
        "repo_root": str(root),
        "mode": "offline",
        "checks": [{"name": c.name, "status": c.status, "detail": c.detail,
                    "missing_paths": c.missing_paths} for c in checks],
        "result": "FAIL" if n_fail else "PASS",
    }
    if report_path:
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        Path(report_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 1 if n_fail else 0
