"""Use an isolated wheel install and a real loopback transport. No production endpoint."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import numpy as np
import pytest

from scripts import run_caas_qwen4_closed_loop as supervisor
from scripts.build_gate4_suite import select
from scripts.package_gate4 import audit_archive, check_content
from urban_energy.behavior.llm.persona import PersonaConfig, load_personas
from urban_energy.behavior.llm.persona_v4 import (
    load_persona_evidence,
    validate_biography_v4,
)
from urban_energy.study.gate4 import GOLD, GROUPS, KIMI, load_physics, validate_suite
from urban_energy.study.gate4_metrics import END, START, measure, paired_tost

ROOT = Path(__file__).resolve().parents[2]
TIER = ROOT / "outputs/wave2a/tier_s"
SUITE = ROOT / "outputs/gate4_suite"
ARCHIVE = ROOT / "outputs/gate4_release_v2/gate4.tar.gz"


def test_v4_evidence_cohort_and_frozen_references():
    suite, cohort = validate_suite(SUITE / "suite.json")
    selected = select(json.loads((TIER / "tier_s.json").read_text())["rows"])
    assert [r["runtime_agent_id"] for r in selected] == [r["runtime_agent_id"] for r in cohort]
    ev = load_persona_evidence(ROOT / "data/local")
    for name, count in ((GOLD, 16), (KIMI, 32)):
        texts = load_personas(PersonaConfig(path=str(SUITE / name))).texts
        installed = load_personas(PersonaConfig(path=str(TIER / name))).texts
        assert len(texts) == count
        assert all(
            texts[pid] == installed[pid] and not validate_biography_v4(texts[pid], ev[pid])
            for pid in texts
        )
    warm: dict[str, str] = {}
    for entry in suite["runs"]:
        sc, wiring, artifact = load_physics(SUITE, entry)
        assert sc.horizon_s == END and artifact.state.elapsed_s == START
        assert sc.calendar_start == "2025-01-01T00:00:00+01:00"
        assert entry["policy"]["llm"]["max_in_flight"] == 32
        assert all(
            o["terminal"]["room_feedback_alpha"] == entry["room_feedback_alpha"]
            for o in wiring["household_overrides"].values()
        )
        group = entry["group"]
        assert warm.setdefault(group, artifact.state_sha256) == artifact.state_sha256
    assert len(set(warm.values())) == 3
    for group, (n, _, _) in GROUPS.items():
        folder = SUITE / group
        for ref in ("P1", "B"):
            rows, stats = measure(folder / ref, folder, cohort[:n])
            assert len(rows) == 2 * n
            assert stats["overall"]["episode_completeness"] == 1
            assert stats["overall"]["offers"] == (n if ref == "P1" else 0)
            if ref == "B":
                assert all(
                    r["service_Kh"] == r["delta_cold_Kh"] == r["event_delta_kWh"] == 0
                    and r["f_tail"] is None
                    for r in rows
                )
    with np.load(SUITE / "traces/traces.npz", allow_pickle=False) as z:
        assert z["occupancy"].shape == (32, 16 * 96)
    assert len((SUITE / "january.epw").read_text().splitlines()) == 384


def test_paired_equivalence_is_clustered_and_undefined_rates_inconclusive():
    rows = [
        {
            "person_id": str(i),
            "day": d,
            "offered": True,
            "accepted": False,
            "withdrew": False,
            "applied_K": 0,
            "arm_cold_Kh": 0,
            "event_delta_kWh": 0,
            "rebound_delta_kWh": 0,
        }
        for i in range(16)
        for d in (1, 2)
    ]
    shifted = [dict(r, arm_cold_Kh=0.15) for r in rows]
    res = paired_tost(rows, list(reversed(shifted)), draws=500)
    assert res["clusters"] == 16
    tests = res["tests"]
    assert tests["accepted"]["verdict"] == "within_margin"
    assert tests["withdrew"]["ci90"] is None
    assert tests["event_delta_kWh"]["verdict"] == "inconclusive"
    assert tests["arm_cold_Kh"]["difference"] == pytest.approx(0.15)
    assert tests["arm_cold_Kh"]["verdict"] == "inconclusive"
    with pytest.raises(ValueError, match="Unpaired"):
        paired_tost(rows[:-1], rows)


def test_inventory_integrity_and_privacy(tmp_path):
    copy = tmp_path / "suite"
    shutil.copytree(SUITE, copy)
    (copy / "january.epw").write_text("unexpected")
    with pytest.raises(ValueError, match="manifest"):
        validate_suite(copy / "suite.json")
    for key in ("Address", "Home", "latitude", "api_key"):
        with pytest.raises(ValueError):
            check_content("person.json", json.dumps({key: "test"}).encode())
    with pytest.raises(ValueError):
        check_content("fake_apikey.txt", b"")
    if ARCHIVE.exists():
        audit_archive(ARCHIVE)


def test_bootstrap_wheelhouse_without_index(tmp_path):
    start = time.monotonic()
    py = supervisor.bootstrap(tmp_path / "sim", SUITE / "wheelhouse", SUITE / "suite.json")
    elapsed = time.monotonic() - start
    print(f"offline venv and wheels {elapsed:.3f}s")
    subprocess.run(
        [
            str(py),
            "-I",
            "-c",
            "import urban_energy,json_repair; assert urban_energy.__version__ == '0.1.0'",
        ],
        check=True,
    )
    with pytest.raises(ValueError, match="fresh"):
        supervisor.bootstrap(tmp_path / "sim", SUITE / "wheelhouse", SUITE / "suite.json")


def test_one_boot_six_runs_and_offline_replays(tmp_path):
    # The worker runs from the extracted release, not from the repository.
    suite = tmp_path / "extracted"
    if ARCHIVE.is_file():
        audit_archive(ARCHIVE)
        shutil.unpack_archive(ARCHIVE, suite, filter="data")
        assert (suite / "suite.json").read_bytes() == (SUITE / "suite.json").read_bytes()
    else:
        shutil.copytree(SUITE, suite)
    validate_suite(suite / "suite.json")
    worker = os.environ.get("GATE4_TEST_PYTHON")
    if not worker:
        py = supervisor.bootstrap(tmp_path / "sim", suite / "wheelhouse", suite / "suite.json")
        # Local dependencies live in the test venv rather than the container's base site.
        site = next((py.parents[1] / "lib").glob("python*/site-packages"))
        (site / "base.pth").write_text(sysconfig.get_path("purelib") + "\n")
        worker = str(py)
    script = suite / "scripts/run_caas_qwen4_closed_loop.py"
    out = tmp_path / "result"
    provider = Path(__file__).with_name("gate4_mock_provider.py").resolve()
    # Stub just the model staging and vLLM executable. Run the actual CLI, supervisor,
    # health checks, HTTP SDK, budget, simulation, replay and summary in subprocesses.
    harness = """
import sys, importlib.util
from pathlib import Path
script, provider, tally = sys.argv[1:4]
spec = importlib.util.spec_from_file_location('caas', script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.verify_model = lambda *args: None
def command(root, ampere):
    assert ampere
    Path(tally+'.boot').open('x').close()
    return [sys.executable, '-I', provider, tally]
mod.command = command
sys.argv = [script, *sys.argv[4:]]
raise SystemExit(mod.main())
"""
    tally = tmp_path / "calls"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            harness,
            str(script),
            str(provider),
            str(tally),
            "--suite",
            str(suite / "suite.json"),
            "--ampere",
            "--python",
            worker,
            "--model-dir",
            str(tmp_path),
            "--output",
            str(out),
            "--start-timeout",
            "15",
            "--timeout",
            "300",
        ],
        cwd=tmp_path,
        # Reproduce the offline container even if the development machine has a vocabulary.
        env={**os.environ, "TIKTOKEN_CACHE_DIR": str(tmp_path / "empty-token-cache")},
        timeout=360,
        capture_output=True,
        text=True,
        check=False,
    )
    log = out / "simulation.log"
    assert proc.returncode == 0, proc.stderr[-800:] + (log.read_text()[-800:] if log.exists() else "")
    status = json.loads((out / "supervisor.json").read_text())
    assert all(status[k] for k in ("provider_valid", "scientific_acceptance", "process_completed"))
    data = json.loads((out / "gate4_summary.json").read_text())
    assert len(data["runs"]) == 6 and not data["errors"]
    calls = tally.read_text().splitlines()
    metrics = data["aggregate"]
    assert metrics["calls"] == len(calls) == metrics["decision_counts"]["strict"]
    assert metrics["episodes"] == metrics["household_days"] == 320
    assert metrics["cached_input_share"] == 0.4 and metrics["rates"]["strict"] == 1
    assert len(data["AS1_minus_Mminus"]) == 2 and data["gold_vs_kimi"]["clusters"] == 16
    assert len(data["references"]) == 6
    offset = 0
    for run in data["runs"]:
        folder = out / "runs" / run["run_id"]
        prompts = [line.split() for line in calls[offset : offset + run["calls"]]]
        offset += run["calls"]
        assert {day for day, _ in prompts} == {"2025-01-15", "2025-01-16"}
        for day, memory in prompts:
            assert bool(int(memory)) == (day == "2025-01-16" and run["variant"] != "Mminus")
        records = [json.loads(line) for line in (folder / "llm_calls.jsonl").read_text().splitlines()]
        assert len(records) == run["calls"] and all(r["estimator"] == "utf8_bytes" for r in records)
        # Even a simultaneous wave of the largest full-schema reservations fits the ledger.
        largest = max(r["input_tokens_est"] for r in records)
        limits = json.loads((folder / "budget.json").read_text())["limits"]
        assert run["input_tokens"] + 32 * largest < limits["max_input_tokens"]
        assert run["replay_byte_identical"] and run["scientific_acceptance"]
        assert (folder / "trace/canonical_outputs.jsonl").read_bytes() == (
            folder / "replay/trace/canonical_outputs.jsonl"
        ).read_bytes()
        assert not (folder / "replay/llm_calls.jsonl").exists()
        assert all(d["acceptance_rate"] == 1 for d in run["days"])
    print("validated", data["python"], metrics["calls"], "loopback calls and six replays")
