"""Config wiring strictness (codex review): misplaced keys must error, not
silently fall back; scenario-declared source/policy act as wiring defaults.
"""
from __future__ import annotations

import yaml
import pytest

from urban_energy.simulation.runner import load_wiring


def _base() -> dict:
    return {
        "scenario": {
            "schema_version": "0.1",
            "run_id": "cfg-test",
            "calendar_start": "2025-01-31T00:00:00+01:00",
            "horizon_s": 600,
            "decision_check_s": 300,
            "physics_substep_s": 60,
            "equipment_mode": "ideal_room_tracking",
            "behavior_source": "synthetic_fixture",
            "resident_policy": "survey_feedback_v0",
            "households": [],
            "persons": [],
            "weather": {"outdoor_temperature_C": 0.0},
        },
        "closed_loop": {},
        "outputs_dir": "@root/outputs",
    }


def _write(tmp_path, raw: dict, name="cfg.yaml"):
    p = tmp_path / name
    p.write_text(yaml.safe_dump(raw))
    return p


def test_top_level_policy_is_a_misplaced_key_error(tmp_path):
    raw = _base()
    raw["policy"] = {"kind": "survey_feedback_v0"}   # the codex-found bug
    p = _write(tmp_path, raw)
    with pytest.raises(ValueError, match="did you mean closed_loop.policy"):
        load_wiring(p)


def test_unknown_closed_loop_key_errors(tmp_path):
    raw = _base()
    raw["closed_loop"]["profile"] = []   # typo of profiles
    p = _write(tmp_path, raw)
    with pytest.raises(ValueError, match="unknown closed_loop keys"):
        load_wiring(p)


def test_scenario_declared_policy_becomes_default(tmp_path):
    p = _write(tmp_path, _base())
    scenario, wiring = load_wiring(p)
    assert wiring["policy"] == "survey_feedback_v0"
    assert wiring["source"] == "synthetic_constant"


def test_conflicting_policy_spec_errors(tmp_path):
    raw = _base()
    raw["closed_loop"]["policy"] = {"kind": "scripted_feedback"}
    p = _write(tmp_path, raw)
    with pytest.raises(ValueError, match="conflicts with scenario.resident_policy"):
        load_wiring(p)


def test_conflicting_source_kind_errors(tmp_path):
    raw = _base()
    raw["closed_loop"]["source"] = {"kind": "archived_trace", "path": "x.csv"}
    p = _write(tmp_path, raw)
    with pytest.raises(ValueError, match="conflicts with scenario.behavior_source"):
        load_wiring(p)


def test_archived_source_allowed_when_declared(tmp_path):
    raw = _base()
    raw["scenario"]["behavior_source"] = "archived_trace"
    raw["closed_loop"]["source"] = {"kind": "hvac15min", "path": "x.csv"}
    p = _write(tmp_path, raw)
    _, wiring = load_wiring(p)   # hvac15min belongs to the archived family
    assert wiring["source"]["kind"] == "hvac15min"


def test_all_shipped_configs_parse(tmp_path):
    """Every shipped run config must load_wiring cleanly — catches exactly
    the survey_synthetic drift found in review."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for cfg in sorted((root / "configs").glob("*.yaml")):
        scenario, wiring = load_wiring(cfg)
        assert scenario.run_id, cfg.name
