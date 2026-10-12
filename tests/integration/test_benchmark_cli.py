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


# ---------------------------------------------------------------------------
# R3-02/R3-03: heterogeneous benchmark arms — frozen config must pass
# load_wiring on its own (scenario declaration synced to the arm's policy
# family) and resolve its input paths from the arm directory.
# ---------------------------------------------------------------------------

LLM_SCENARIO = dict(
    SCENARIO,
    run_id="bench-hetero",
    resident_policy="llm",
    permissions={"1": ["request_local_setpoint"],
                 "2": ["request_local_setpoint"]},
    households=[
        {"household_id": "h001", "C_J_K": 1e7, "UA_W_K": 100.0,
         "initial_temperature_C": 18.4, "initial_target_C": 18.4,
         "heating_capacity_W": 3500.0, "parameter_source": "synthetic"},
        {"household_id": "h002", "C_J_K": 1e7, "UA_W_K": 100.0,
         "initial_temperature_C": 18.4, "initial_target_C": 18.4,
         "heating_capacity_W": 3500.0, "parameter_source": "synthetic"},
    ],
    persons=[
        {"person_id": "1", "household_id": "h001",
         "comfort_low_C": 19.0, "comfort_high_C": 22.0},
        {"person_id": "2", "household_id": "h002",
         "comfort_low_C": 19.0, "comfort_high_C": 22.0},
    ],
)

PROFILES2 = [
    dict(PROFILES[0], person_id="1", household_id="h001"),
    dict(PROFILES[0], person_id="2", household_id="h002"),
]

_LLM_POLICY = {
    "kind": "llm",
    "persona": {"path": "@root/data/fixtures/synthetic/personas/"
                        "two_residents.json",
                "variant": "original", "on_missing": "error"},
    "llm": {"mode": "mock", "model": "mock-model",
            "mock_action": {"action_type": "request_local_setpoint",
                            "setpoint_C": 20.5, "reason": "review"}},
}


def _hetero_cfg(tmp_path: Path, persona_path: str) -> Path:
    import copy
    pol = copy.deepcopy(_LLM_POLICY)
    if persona_path is not None:
        pol["persona"]["path"] = persona_path
    cfg = {
        "scenario": LLM_SCENARIO,
        "closed_loop": {
            "policy": pol,
            "source": {"kind": "synthetic_constant", "occupants_present": 1,
                       "activity_code": "leisure_home",
                       "non_hvac_electric_power_W": 100.0},
            "benchmark": {"policies": [
                copy.deepcopy(_LLM_POLICY),
                {"kind": "survey_feedback_v0", "profiles": PROFILES2,
                 "params": {"reaction_delay_s": 0}},
            ]},
        },
        "outputs_dir": str(tmp_path / "out"),
    }
    p = tmp_path / "bench.yaml"
    p.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return p


def _partial_benchmark(cfg: Path, monkeypatch, ticks: int = 1) -> int:
    import urban_energy.simulation.cli as cli
    orig = cli.run_closed_loop

    async def partial(**kw):
        kw["max_ticks"] = ticks
        return await orig(**kw)
    monkeypatch.setattr(cli, "run_closed_loop", partial)
    try:
        return cli.benchmark_offline(str(cfg))
    finally:
        monkeypatch.setattr(cli, "run_closed_loop", orig)


def test_heterogeneous_arms_resume_with_own_identity(tmp_path, monkeypatch):
    """R3-02: an LLM-declared base config produces llm + survey arms whose
    frozen configs declare the ARM's family and resume independently."""
    rc = _partial_benchmark(_hetero_cfg(tmp_path, None), monkeypatch)
    assert rc == 1, "all arms partial under the forced max_ticks"
    arms = sorted((tmp_path / "out").glob("bench-hetero-bench-*"))
    assert len(arms) == 2
    for arm in arms:
        eff = yaml.safe_load((arm / "effective_config.yaml").read_text())
        kind = eff["closed_loop"]["policy"]["kind"]
        declared = eff["scenario"]["resident_policy"]
        if kind == "survey_feedback_v0":
            assert declared == "survey_feedback_v0"
        else:
            assert declared == "llm"
        # frozen file is loadable on its own and resumes to completion
        from urban_energy.simulation.runner import load_wiring
        load_wiring(arm / "effective_config.yaml")
        assert resume_offline(str(arm)) == 0, arm.name
        status = json.loads((arm / "status.json").read_text())
        assert status["status"] == "completed"
        assert status["policy"] == kind


def test_frozen_config_resolves_input_paths(tmp_path, monkeypatch):
    """R3-03: a relative persona path in the base config is normalized to
    absolute in each arm's frozen config — resume resolves the SAME input
    from inside the arm directory regardless of cwd."""
    personas = tmp_path / "personas.json"
    personas.write_text(json.dumps([
        {"id": "1", "name": "R1",
         "background_story": "fictional resident one"},
        {"id": "2", "name": "R2",
         "background_story": "fictional resident two"},
    ]))
    cfg = _hetero_cfg(tmp_path, "personas.json")
    import copy, urban_energy.simulation.cli as cli
    raw = yaml.safe_load(cfg.read_text())
    raw["closed_loop"]["benchmark"] = {
        "policies": [copy.deepcopy(_LLM_POLICY)]}
    raw["closed_loop"]["benchmark"]["policies"][0][
        "persona"] = {"path": "personas.json"}
    cfg.write_text(yaml.safe_dump(raw, sort_keys=False))

    assert _partial_benchmark(cfg, monkeypatch) == 1  # forced partial
    arms = list((tmp_path / "out").glob("bench-hetero-bench-*"))
    assert len(arms) == 1
    eff = yaml.safe_load(
        (arms[0] / "effective_config.yaml").read_text())
    frozen_path = eff["closed_loop"]["policy"]["persona"]["path"]
    assert Path(frozen_path).is_absolute()
    assert Path(frozen_path) == personas.resolve()
    # resume from inside the arm dir resolves the original input file
    assert resume_offline(str(arms[0])) == 0


def test_manifest_records_consumed_input_hashes(tmp_path):
    """R4-02: _write_manifest hashes every declared+consumed input resolved
    against the run's ORIGINAL config dir — relative, @root and absolute
    spellings of the same file hash identically, and an unresolvable
    declared input is an explicit error, never a silent skip."""
    import hashlib
    from urban_energy.simulation.cli import _write_manifest

    data = tmp_path / "trace.csv"
    data.write_text("t,a\n0,1\n")
    expected = hashlib.sha256(data.read_bytes()).hexdigest()
    scenario = ScenarioConfig.model_validate(SCENARIO)
    run_dir = tmp_path / "r"
    run_dir.mkdir()
    eff = run_dir / "effective_config.yaml"
    eff.write_text("scenario: {}\n")

    for spelling in ("trace.csv", str(data)):
        wiring = {"policy": "survey_feedback_v0",
                  "source": {"kind": "archived_trace", "path": spelling}}
        _write_manifest(run_dir, eff, scenario, wiring,
                        input_base=tmp_path, repo_root=REPO)
        man = json.loads((run_dir / "manifest.json").read_text())
        assert man["input_hashes"] == {str(data.resolve()): expected}, (
            f"{spelling}: {man['input_hashes']}")

    # @root spelling of the repo fixture resolves through repo_root
    root_file = REPO / "data" / "fixtures" / "synthetic" / "personas" / \
        "two_residents.json"
    wiring = {"policy": {"kind": "llm",
                         "persona": {"path": "@root/data/fixtures/"
                                     "synthetic/personas/"
                                     "two_residents.json"}},
              "source": "synthetic_constant"}
    _write_manifest(run_dir, eff, scenario, wiring,
                    input_base=tmp_path, repo_root=REPO)
    man = json.loads((run_dir / "manifest.json").read_text())
    assert man["input_hashes"][str(root_file.resolve())] == \
        hashlib.sha256(root_file.read_bytes()).hexdigest()

    # a declared input that cannot be resolved is an error, not {}
    with pytest.raises(ValueError, match="cannot record declared input"):
        _write_manifest(
            run_dir, eff, scenario,
            {"policy": "survey_feedback_v0",
             "source": {"kind": "archived_trace", "path": "missing.csv"}},
            input_base=tmp_path, repo_root=REPO)
