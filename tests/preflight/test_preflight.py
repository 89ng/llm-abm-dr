"""Preflight and cwd-independent path resolution tests (E02, E03)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC = ROOT / "configs" / "synthetic.yaml"
LOCAL = ROOT / "configs" / "local_baseline.yaml"


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "urban_energy", *args],
        cwd=cwd, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "URBAN_ENERGY_ROOT": str(ROOT)},
    )


def test_preflight_synthetic_from_repo_root() -> None:
    r = _run(["preflight", "--config", str(SYNTHETIC)], cwd=ROOT)
    print(r.stdout, r.stderr)
    assert r.returncode == 0
    assert "PASS" in r.stdout


def test_preflight_from_other_cwd_same_result() -> None:
    a = _run(["preflight", "--config", str(SYNTHETIC)], cwd=ROOT)
    b = _run(["preflight", "--config", str(SYNTHETIC)], cwd=Path("/tmp"))
    assert a.returncode == b.returncode == 0
    assert a.stdout == b.stdout


def test_preflight_missing_input_reports_exact_path(tmp_path: Path) -> None:
    cfg = tmp_path / "broken.yaml"
    cfg.write_text(
        "scenario:\n"
        "  run_id: broken\n"
        "  horizon_s: 300\n"
        "  decision_check_s: 300\n"
        "  physics_substep_s: 60\n"
        "  equipment_mode: ideal_room_tracking\n"
        "  behavior_source: synthetic_fixture\n"
        "  resident_policy: scripted_feedback\n"
        "  households: []\n"
        "inputs:\n"
        "  missing_file: /nonexistent/path/never_exists.csv\n",
        encoding="utf-8",
    )
    r = _run(["preflight", "--config", str(cfg)], cwd=ROOT)
    assert r.returncode == 1
    assert "/nonexistent/path/never_exists.csv" in r.stdout


def test_preflight_report_written(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    r = _run(
        ["preflight", "--config", str(SYNTHETIC), "--report", str(report)], cwd=ROOT)
    assert r.returncode == 0
    data = json.loads(report.read_text())
    assert data["result"] == "PASS"
    assert all("api_key" not in c["name"] for c in data["checks"])
