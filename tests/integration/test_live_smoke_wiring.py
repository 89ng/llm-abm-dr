"""Live-smoke wiring: budget/profile checkpoint binding & entry gates.

These run with the SCRIPTED AS1 double — the live flag only adds the
live_smoke block, budget and profile binding; no real endpoint is
touched offline (endpoint-mode under --mode offline must fail loudly).
"""
from __future__ import annotations

import asyncio
import json

import pytest

from urban_energy.simulation.runner import load_wiring, run_closed_loop


def _cfg(tmp_path, *, profile="original", stage="t"):
    import yaml
    cfg = {
        "scenario": {
            "schema_version": "0.1",
            "run_id": "live-wire-test",
            "mode": "offline",
            "calendar_start": "2025-01-31T08:00:00+01:00",
            "calendar_timezone": "Europe/Zurich",
            "id_namespace": "agentsv3",
            "horizon_s": 600,
            "decision_check_s": 300,
            "physics_substep_s": 60,
            "thermal_model": "rc_1r1c",
            "equipment_mode": "ideal_room_tracking",
            "behavior_source": "synthetic_fixture",
            "resident_policy": "llm",
            "seed_spec": {"replicate_id": "r000", "base_seed": 1,
                          "channels": ["traits"]},
            "permissions": {"1": ["request_local_setpoint"]},
            "households": [{
                "household_id": "h001", "building_id": "b001",
                "C_J_K": 1e7, "UA_W_K": 100.0,
                "initial_temperature_C": 18.4,
                "initial_target_C": 18.4,
                "heating_capacity_W": 3500.0,
                "heating_source": "heat_pump",
                "cop_model": "constant_fixture", "cop": 3.5,
                "cooling_enabled": False,
                "parameter_source": "entirely_synthetic"}],
            "persons": [{
                "person_id": "1", "household_id": "h001",
                "T_pref_C": 20.0, "comfort_low_C": 19.0,
                "comfort_high_C": 22.0,
                "trait_source": "agentsV3_scenario"}],
            "weather": {"outdoor_temperature_C": 0.0,
                        "solar_gain_W": 0.0,
                        "source": "synthetic_constant"},
        },
        "closed_loop": {
            "policy": {
                "kind": "as1",
                "persona": {"texts": {"1": "test resident"},
                            "variant": "original",
                            "on_missing": "error"},
                "llm": {"mode": "scripted"},
                "comfort": {"discomfort_trigger_s": 600}},
            "source": {"kind": "synthetic_constant",
                       "occupants_present": 1,
                       "activity_code": "leisure_home",
                       "non_hvac_electric_power_W": 150.0},
            "live_smoke": {
                "stage": stage,
                "api_call_profile": profile,
                "smoke_overrides": {"extra_body": {
                    "chat_template_kwargs": {"enable_thinking": False}}},
                "budget": {
                    "state_path": str(tmp_path / "round_budget.json"),
                    "max_attempts": 200,
                    "max_input_tokens": 1000000,
                    "max_output_tokens": 100000,
                    "wall_seconds": 1800,
                    "prior_attempts": 1}},
        },
    }
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


def _run(scenario, wiring, run_dir, cfg, tmp_path, **kw):
    return asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=cfg.parent, repo_root=tmp_path, **kw))


def test_live_checkpoint_binds_profile_and_budget(tmp_path):
    cfg = _cfg(tmp_path)
    scenario, wiring = load_wiring(cfg)
    run_dir = tmp_path / "out" / scenario.run_id
    st = _run(scenario, wiring, run_dir, cfg, tmp_path, live=True)
    assert st["status"] == "completed"
    assert st["mode"] == "live-smoke"
    assert st["live"]["api_call_profile"] == "original"
    assert st["live"]["budget"]["attempts"] == 1  # prior auth request
    assert st["live"]["effective_request_config"][
        "api_call_profile"] == "original"
    assert st["live"]["effective_request_config"][
        "declared_smoke_overrides"]["extra_body"][
        "chat_template_kwargs"]["enable_thinking"] is False
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    assert cp["live"]["api_call_profile"] == "original"
    assert cp["live"]["live_budget"]["attempts"] == 1
    shared = json.loads((tmp_path / "round_budget.json").read_text())
    assert shared["state"]["attempts"] == 1


def test_live_resume_refuses_profile_change(tmp_path):
    cfg = _cfg(tmp_path, profile="original")
    scenario, wiring = load_wiring(cfg)
    run_dir = tmp_path / "out" / scenario.run_id
    _run(scenario, wiring, run_dir, cfg, tmp_path,
         live=True, max_ticks=1)
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    wiring2 = dict(wiring)
    live2 = dict(wiring["live_smoke"])
    live2["api_call_profile"] = "llm-abm-smoke"
    wiring2["live_smoke"] = live2
    with pytest.raises(ValueError, match="api_call_profile"):
        _run(scenario, wiring2, run_dir, cfg, tmp_path,
             live=True, resume_state=cp)


def test_live_resume_continues_same_profile(tmp_path):
    cfg = _cfg(tmp_path, profile="llm-abm-smoke")
    scenario, wiring = load_wiring(cfg)
    run_dir = tmp_path / "out" / scenario.run_id
    _run(scenario, wiring, run_dir, cfg, tmp_path,
         live=True, max_ticks=1)
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    st = _run(scenario, wiring, run_dir, cfg, tmp_path,
              live=True, resume_state=cp)
    assert st["status"] == "completed"


def test_live_checkpoint_refused_under_offline(tmp_path):
    cfg = _cfg(tmp_path)
    scenario, wiring = load_wiring(cfg)
    run_dir = tmp_path / "out" / scenario.run_id
    _run(scenario, wiring, run_dir, cfg, tmp_path,
         live=True, max_ticks=1)
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    # resuming a live checkpoint WITHOUT live mode must refuse
    with pytest.raises(ValueError, match="live"):
        _run(scenario, wiring, run_dir, cfg, tmp_path,
             live=False, resume_state=cp)


def test_endpoint_mode_rejected_offline(tmp_path):
    """policy.llm.mode: endpoint under the offline path is a wiring
    error — real calls are only reachable via --mode live-smoke."""
    import yaml
    cfg = _cfg(tmp_path)
    raw = yaml.safe_load(cfg.read_text())
    raw["closed_loop"]["policy"]["llm"]["mode"] = "endpoint"
    raw["closed_loop"]["policy"]["llm"]["base_url"] = "http://x/v1"
    raw["closed_loop"]["policy"]["llm"]["model"] = "m"
    cfg.write_text(yaml.safe_dump(raw))
    scenario, wiring = load_wiring(cfg)
    with pytest.raises(ValueError, match="live-smoke"):
        _run(scenario, wiring, tmp_path / "o", cfg, tmp_path, live=False)


def test_live_mode_requires_live_smoke_block(tmp_path):
    import yaml
    cfg = _cfg(tmp_path)
    raw = yaml.safe_load(cfg.read_text())
    del raw["closed_loop"]["live_smoke"]
    cfg.write_text(yaml.safe_dump(raw))
    scenario, wiring = load_wiring(cfg)
    with pytest.raises(ValueError, match="live_smoke"):
        _run(scenario, wiring, tmp_path / "o", cfg, tmp_path, live=True)


def test_request_config_preview_profiles(tmp_path):
    from urban_energy.simulation.cli import request_config_preview
    cfg = _cfg(tmp_path)
    orig = request_config_preview(str(cfg), "original")
    smoke = request_config_preview(str(cfg), "llm-abm-smoke")
    assert orig["applied_overrides"] == {}
    assert smoke["applied_overrides"]["extra_body"][
        "chat_template_kwargs"]["enable_thinking"] is False
    # switching the profile changes ONLY the injected overrides
    assert orig["service"] == smoke["service"]
    assert orig["concurrency"] == smoke["concurrency"]
    assert orig["budget_limits"] == smoke["budget_limits"]
    blob = json.dumps(orig)
    assert "sk-" not in blob and "api_key\"" not in blob
