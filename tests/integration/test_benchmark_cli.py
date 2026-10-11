"""Benchmark arm identity + resume binding (round-2 review R2-04/R2-05).

- shared profiles are normalized once and pinned into every arm's frozen
  effective config — switching policy must not drop the common profile;
- each arm's manifest points at its own effective_config.yaml;
- resume refuses when the effective config's policy kind diverges from the
  manifest (the "survey arm resumes as llm" counterexample).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.cli import (
    _write_manifest,
    benchmark_offline,
    resume_offline,
)
from urban_energy.simulation.runner import run_closed_loop

REPO = Path(__file__).resolve().parents[2]

SCENARIO = {
    "schema_version": "0.1", "run_id": "bench-review",
    "calendar_start": "2025-01-31T08:00:00+01:00",
    "calendar_timezone": "Europe/Zurich",
    "horizon_s": 600, "decision_check_s": 300, "physics_substep_s": 60,
    "thermal_model": "rc_1r1c", "equipment_mode": "ideal_room_tracking",
    "behavior_source": "synthetic_fixture",
    "resident_policy": "survey_feedback_v0",
    "permissions": {"p001": ["request_local_setpoint"]},
    "households": [{
        "household_id": "h001", "C_J_K": 1e7, "UA_W_K": 100.0,
        "initial_temperature_C": 18.4, "initial_target_C": 18.4,
        "heating_capacity_W": 3500.0, "parameter_source": "synthetic"}],
    "persons": [{"person_id": "p001", "household_id": "h001",
                 "comfort_low_C": 19.0, "comfort_high_C": 22.0}],
    "weather": {"outdoor_temperature_C": 0.0, "solar_gain_W": 0.0},
    "seed_spec": {"replicate_id": "r000", "base_seed": 41},
}

PROFILES = [{
    "kind": "resident_traits", "person_id": "p001", "household_id": "h001",
    "T_pref_C": 20.0, "comfort_low_C": 19.0, "comfort_high_C": 22.0,
    "dr_delta_class": "1_2", "adjust_category": "sometimes",
    "comfort_source": "review", "trait_source": {"comfort": "review_profile"}}]


def _bench_cfg(tmp_path: Path) -> Path:
    cfg = {
        "scenario": SCENARIO,
        "closed_loop": {
            "policy": {"kind": "survey_feedback_v0",
                       "profiles": PROFILES,
                       "params": {"reaction_delay_s": 0}},
            "source": {"kind": "synthetic_constant", "occupants_present": 1,
                       "activity_code": "leisure_home",
                       "non_hvac_electric_power_W": 100.0},
            "benchmark": {"policies": [
                {"kind": "survey_feedback_v0"},
                {"kind": "scripted_feedback",
                 "setpoint_C": 20.0, "interval_s": 300}]},
        },
        "outputs_dir": str(tmp_path / "out"),
    }
    p = tmp_path / "bench.yaml"
    p.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return p


def test_arms_freeze_effective_config_with_shared_profiles(tmp_path):
    rc = benchmark_offline(str(_bench_cfg(tmp_path)))
    assert rc == 0
    arms = sorted((tmp_path / "out").glob("bench-review-bench-*"))
    assert len(arms) == 2
    for arm in arms:
        eff = yaml.safe_load((arm / "effective_config.yaml").read_text())
        pol = eff["closed_loop"]["policy"]
        # every arm carries the SAME pinned profile records — the scripted
        # arm declared no profiles of its own but must not lose them
        assert pol["profiles"] == PROFILES
        manifest = json.loads((arm / "manifest.json").read_text())
        assert manifest["config_path"] == str(arm / "effective_config.yaml")


def test_resume_refuses_policy_kind_switch(tmp_path):
    """The counterexample: an arm checkpoint must not resume under a
    different policy kind (R2-04)."""
    scenario = ScenarioConfig.model_validate(SCENARIO)
    wiring = {"policy": {"kind": "survey_feedback_v0", "profiles": PROFILES},
              "source": "synthetic_constant"}
    run_dir = tmp_path / "arm"
    run_dir.mkdir()
    eff = run_dir / "effective_config.yaml"
    eff.write_text(yaml.safe_dump({
        "scenario": SCENARIO,
        "closed_loop": wiring,
        "outputs_dir": str(tmp_path / "out")}, sort_keys=False))
    _write_manifest(run_dir, eff, scenario, wiring)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=REPO, max_ticks=1))
    assert status["status"] == "partial"

    # tamper: the "same" run config now names a different policy kind
    eff.write_text(yaml.safe_dump({
        "scenario": SCENARIO,
        "closed_loop": {"policy": {"kind": "scripted_feedback",
                                   "profiles": PROFILES},
                        "source": "synthetic_constant"},
        "outputs_dir": str(tmp_path / "out")}, sort_keys=False))
    # manifest sha also covers the file — rewrite it to isolate the
    # policy-kind gate (an attacker-proof sha check is a separate layer)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    import hashlib
    manifest["config_sha256"] = hashlib.sha256(
        eff.read_bytes()).hexdigest()
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    assert resume_offline(str(run_dir)) == 2

    # and the untampered arm resumes cleanly
    eff.write_text(yaml.safe_dump({
        "scenario": SCENARIO, "closed_loop": wiring,
        "outputs_dir": str(tmp_path / "out")}, sort_keys=False))
    manifest["config_sha256"] = hashlib.sha256(
        eff.read_bytes()).hexdigest()
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    assert resume_offline(str(run_dir)) == 0
