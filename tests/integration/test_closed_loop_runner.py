"""M5 stage-1 closed-loop runner: real wiring through one causal path.

Proves: behavior source -> observation freeze -> survey/scripted policy ->
deterministic resolver -> M2 thermal backend -> comfort evaluator ->
feedback -> atomic checkpoint, plus resume equivalence.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import load_wiring, run_closed_loop

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "configs" / "synthetic_closed_loop.yaml"


def _scenario_dict() -> dict:
    return {
        "schema_version": "0.1",
        "run_id": "it-cl",
        "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "calendar_timezone": "Europe/Zurich",
        "horizon_s": 10800,  # 36 ticks @ 300 s
        "decision_check_s": 300,
        "physics_substep_s": 60,
        "thermal_model": "rc_1r1c",
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "survey_feedback_v0",
        "permissions": {
            "p001": ["request_local_setpoint", "accept_dr",
                     "decline_dr", "withdraw_dr"],
        },
        "households": [{
            "household_id": "h001", "building_id": "b001",
            "C_J_K": 10000000.0, "UA_W_K": 100.0,
            "initial_temperature_C": 18.4, "initial_target_C": 18.4,
            "heating_capacity_W": 3500.0, "heating_source": "heat_pump",
            "cop": 3.5, "cooling_enabled": False,
            "parameter_source": "entirely_synthetic",
        }],
        "persons": [{
            "person_id": "p001", "household_id": "h001",
            "T_pref_C": 20.0, "comfort_low_C": 19.0,
            "comfort_high_C": 22.0, "trait_source": "synthetic_fixture",
        }],
        "weather": {"outdoor_temperature_C": 0.0, "solar_gain_W": 30.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _wiring(policy: str = "survey_feedback_v0") -> dict:
    return {
        "policy": {"kind": policy, "params": {
            "lambda0_default_per_h": 0.8, "g_k_cold_per_K": 0.6,
            "g_k_discomfort_per_h": 0.3, "reaction_delay_s": 0,
            "cooldown_s": 600, "max_single_adjust_K": 1.0,
        }},
        "source": {"kind": "synthetic_constant", "occupants_present": 1,
                   "activity_code": "at_home_leisure",
                   "non_hvac_electric_power_W": 150.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _run(tmp_path: Path, wiring: dict, resume_state=None,
         max_ticks=None, name="r", scenario_dict: dict | None = None,
         policy=None) -> dict:
    scenario = ScenarioConfig.model_validate(
        scenario_dict or _scenario_dict())
    run_dir = tmp_path / name
    return asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=REPO,
        resume_state=resume_state, max_ticks=max_ticks, policy=policy))


def _trace(run_dir: Path, name: str) -> list[dict]:
    f = run_dir / "trace" / f"{name}.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines() if l.strip()]


def test_survey_policy_drives_physics_and_comfort(tmp_path):
    status = _run(tmp_path, _wiring(), name="full")
    assert status["status"] == "completed"
    run_dir = tmp_path / "full"

    actions = _trace(run_dir, "actions")
    assert actions, "cold room must produce a setpoint request"
    assert all(a["action_type"] == "request_local_setpoint" for a in actions)

    steps = _trace(run_dir, "steps".replace("steps", "step_results"))
    assert len(steps) == 36
    targets = [s["next_state"]["households"]["h001"]["room_target_C"]
               for s in steps]
    assert max(targets) > 18.4, "applied control must change the target"
    temps = [s["next_state"]["households"]["h001"]["T_air_C"] for s in steps]
    assert abs(temps[-1] - targets[-1]) < 0.05, (
        "ideal tracking must converge to the applied target")

    fb = _trace(run_dir, "feedback")[-1]["persons"][0]
    assert fb["comfort_state"]["occupied_cold_degree_hours"] > 0
    ckpt = json.loads((run_dir / "checkpoint.json").read_text())
    assert ckpt["tick"] == 35 and ckpt["elapsed_s"] == 10800


def test_resume_equivalence(tmp_path):
    wiring = _wiring()
    _run(tmp_path, wiring, name="full")
    partial = _run(tmp_path, wiring, max_ticks=18, name="part")
    assert partial["status"] == "partial"
    ckpt = json.loads((tmp_path / "part" / "checkpoint.json").read_text())
    assert ckpt["tick"] == 17
    resumed = _run(tmp_path, wiring, resume_state=ckpt, name="part")
    assert resumed["status"] == "completed"

    full_steps = _trace(tmp_path / "full", "step_results")
    part_steps = _trace(tmp_path / "part", "step_results")
    assert full_steps == part_steps, (
        "resume must reproduce identical physics/decisions")
    assert _trace(tmp_path / "full", "feedback") == _trace(
        tmp_path / "part", "feedback")


def test_ventilation_half_open_window_and_resume(tmp_path):
    import yaml

    scenario_dict = _scenario_dict() | {"horizon_s": 1800, "permissions": {}}
    baseline_wiring = _wiring() | {"household_overrides": {"h001": {"area_m2": 100.0}}}
    ventilation = {"windows": [{
        "start_s": 600, "end_s": 1200, "extra_ach_by_household": {"h001": 0.4},
    }]}
    cfg_path = tmp_path / "ventilation.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "scenario": scenario_dict,
        "closed_loop": baseline_wiring | {"extra_ventilation": ventilation},
    }))
    _, wiring = load_wiring(cfg_path)
    _run(tmp_path, baseline_wiring, name="baseline", scenario_dict=scenario_dict)
    _run(tmp_path, wiring, name="ventilated", scenario_dict=scenario_dict)
    nominal = _trace(tmp_path / "baseline", "step_results")
    ventilated = _trace(tmp_path / "ventilated", "step_results")
    assert [step["elapsed_s"] for step in ventilated] == list(range(0, 1800, 300))
    for ordinary, extra in zip(nominal, ventilated, strict=True):
        delta_loss = (extra["households"][0]["envelope_heat_W_avg"]
                      - ordinary["households"][0]["envelope_heat_W_avg"])
        expected_loss = -18.4 * (0.33 * 100.0 * 2.5 * 0.4)
        assert delta_loss == pytest.approx(
            expected_loss if 600 <= extra["elapsed_s"] < 1200 else 0.0, abs=1e-6
        )

    # Both a baseline warmup ending at the first edge and a checkpoint
    # written by the ventilation run must continue the same trajectory.
    for initial, ticks in [(baseline_wiring, 2), (wiring, 3), (wiring, 4)]:
        part_name = f"partial-{ticks}"
        _run(tmp_path, initial, max_ticks=ticks, name=part_name, scenario_dict=scenario_dict)
        checkpoint = json.loads((tmp_path / part_name / "checkpoint.json").read_text())
        if initial is wiring:
            with pytest.raises(ValueError, match="extra ventilation schedule changed"):
                _run(tmp_path, baseline_wiring, resume_state=checkpoint, name=part_name,
                     scenario_dict=scenario_dict)
        _run(tmp_path, wiring, resume_state=checkpoint, name=part_name,
             scenario_dict=scenario_dict)
        assert _trace(tmp_path / part_name, "step_results") == ventilated


def test_scripted_policy_uses_same_path(tmp_path):
    status = _run(tmp_path, _wiring("scripted_feedback"), name="sc")
    assert status["status"] == "completed"
    steps = _trace(tmp_path / "sc", "step_results")
    assert len(steps) == 36
    # same resolver/backend path: physics still only moves via physics step
    assert all(s["dt_s"] == 300 for s in steps)


def test_cli_config_loads_and_runs(tmp_path):
    scenario, wiring = load_wiring(CONFIG)
    assert scenario.run_id == "cl-survey-cold-room"
    run_dir = tmp_path / "cfg"
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=CONFIG.parent, repo_root=REPO))
    assert status["status"] == "completed"
    assert (run_dir / "checkpoint.json").exists()
    assert (run_dir / "trace" / "validated_controls.jsonl").exists()


# ------------------------------------------------------ archived trace path
ARCHIVED_CONFIG = REPO / "configs" / "archived_trace_closed_loop.yaml"
RAND48 = REPO / "data/local/raw/traces/rand48.csv"


@pytest.mark.skipif(not RAND48.exists(),
                    reason="local raw trace not available")
def test_archived_trace_survey_closed_loop(tmp_path):
    """Archived rand48 activities + survey_feedback_v0 + M2 physics.

    Shortened horizon (4 h) for test speed; the full 48 h config is
    exercised by `run --config configs/archived_trace_closed_loop.yaml`.
    """
    scenario, wiring = load_wiring(ARCHIVED_CONFIG)
    scenario = scenario.model_copy(update={"horizon_s": 14400})
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=ARCHIVED_CONFIG.parent, repo_root=REPO))
    assert status["status"] == "completed"

    frames = _trace(tmp_path / "r", "behavior_frames")
    assert len(frames) == 48
    # real activity mapping: frames carry mapped codes and occupancy that
    # differs across households (trace is real, not constant)
    codes = {h.get("activity_code") for f in frames for h in f["households"]}
    assert len(codes) > 3
    occ = [h.get("occupants_present") for f in frames
           for h in f["households"]]
    assert 0 in occ and 1 in occ, "real trace must vary occupancy"
    steps = _trace(tmp_path / "r", "step_results")
    assert all(s["dt_s"] == 300 for s in steps)
    fbs = _trace(tmp_path / "r", "feedback")
    cs = fbs[-1]["persons"]
    assert any((p["comfort_state"] or {}).get("occupied_degree_hours", 0)
               is not None for p in cs)


# ------------------------------------------- review-B defect regressions
def test_person_presence_canonical_vocabulary():
    """Review B defects #1/#3: contract-legal frames must not crash, and
    canonical away codes (work_away/commute/...) mark the person absent."""
    from urban_energy.contracts import HouseholdBehavior
    from urban_energy.simulation.runner import _person_segment_presence

    # occupancy_semantics=None but occupants_present set: contract-legal,
    # previously AttributeError on .value
    hb = HouseholdBehavior(
        household_id="h1", occupants_present=1, occupancy_semantics=None)
    assert _person_segment_presence(hb, "p1") is True

    hb0 = HouseholdBehavior(household_id="h1", occupants_present=0)
    assert _person_segment_presence(hb0, "p1") is False

    # canonical away code in person_activity -> absent even when count>0
    hb_away = HouseholdBehavior(
        household_id="h1", occupants_present=1,
        person_activity={"p1": "commute", "p2": "leisure_home"})
    assert _person_segment_presence(hb_away, "p1") is False
    assert _person_segment_presence(hb_away, "p2") is True

    # away per-person code overrides a True household-level boolean
    hb_bool = HouseholdBehavior(
        household_id="h1", household_occupied=True,
        occupancy_semantics="household_presence_boolean",
        person_activity={"p1": "work_away"})
    assert _person_segment_presence(hb_bool, "p1") is False
    # unknown-coded activity falls back to the household signal
    hb_unk = HouseholdBehavior(
        household_id="h1", household_occupied=True,
        occupancy_semantics="household_presence_boolean",
        person_activity={"p1": "unknown"})
    assert _person_segment_presence(hb_unk, "p1") is True


# ------------------------------------------------- equipment-mode coverage
_WCC = {"t_supply_ref_C": 45.0, "t_out_ref_C": 0.0, "slope": 1.0,
        "t_supply_min_C": 25.0, "t_supply_max_C": 60.0}
_EMITTER = {"ua_emitter_W_K": 200.0, "max_flow_kg_s": 0.02,
            "fixed_opening": 1.0}
_TERMINAL = {"proportional_band_K": 2.0, "half_band_K": 0.5}


@pytest.mark.parametrize("mode", [
    "ideal_room_tracking", "wcc_fixed_terminal",
    "wcc_proportional_terminal", "wcc_hysteresis_terminal",
])
def test_equipment_modes_same_policy(tmp_path, mode):
    """D-spec stage-1: scripted policy + all four control modes through the
    same resolver/backend path; semantics differ, plumbing doesn't."""
    sc = _scenario_dict()
    sc["equipment_mode"] = mode
    sc["horizon_s"] = 5400  # 18 ticks
    wiring = _wiring("scripted_feedback")
    if mode != "ideal_room_tracking":
        wiring["household_overrides"] = {"h001": {
            "equipment_mode": mode, "emitter": _EMITTER,
            "terminal": _TERMINAL}}
        wiring["buildings"] = {"b001": {
            "building_id": "b001", "wcc": _WCC}}
    status = _run(tmp_path, wiring, name="r", scenario_dict=sc)
    assert status["status"] == "completed"
    steps = _trace(tmp_path / "r", "step_results")
    assert len(steps) == 18
    t_end = steps[-1]["next_state"]["households"]["h001"]
    vcs = _trace(tmp_path / "r", "validated_controls")
    rejected = [o for vc in vcs for o in vc["outcomes"]
                if o["status"] != "accepted"]
    heat_kwh = sum(s["households"][0]["thermal_delivered_kWh"]
                   for s in steps)
    if mode == "wcc_fixed_terminal":
        # no local setpoint capability: the room warms only via the fixed
        # terminal + WCC supply; a resident request must not move the target
        assert rejected, "fixed-terminal mode must not expose setpoint"
        assert t_end["room_target_C"] in (None, 18.4)
        assert t_end["T_air_C"] > 18.4, "WCC supply must still heat the room"
    elif mode == "ideal_room_tracking":
        assert t_end["T_air_C"] > 18.4
    else:
        # terminal modes: room starts AT target so the valve is initially
        # closed and the room drifts cold; the resident's raised target
        # re-opens the terminal. Assert the request took effect physically,
        # not instant comfort.
        assert t_end["room_target_C"] > 18.4, (
            f"{mode}: resident request must move the terminal target")
        assert heat_kwh > 0.0, f"{mode}: WCC supply must deliver heat"


def test_observation_delta_is_completed_interval(tmp_path):
    """R2-02: observation_delta_s reports the last COMPLETED interval,
    including event/horizon splits and the short final interval."""
    scenario = _scenario_dict() | {"horizon_s": 1300}
    wiring = _wiring()
    wiring["events"] = [{"event_id": "split-700",
                         "event_type": "review_split",
                         "effective_sim_s": 700, "person_id": "p001"}]
    _run(tmp_path, wiring, name="split", scenario_dict=scenario)
    obs = _trace(tmp_path / "split", "observations")
    elapsed = [o["elapsed_s"] for o in obs]
    # the 700s event must split the interval: 600->700->1000
    assert elapsed == [0, 300, 600, 700, 1000]
    for i, o in enumerate(obs):
        expected = 0 if i == 0 else o["elapsed_s"] - elapsed[i - 1]
        assert o["observation_delta_s"] == expected, (
            f"tick {i}: declared {o['observation_delta_s']} "
            f"!= completed {expected}")


def test_observation_delta_survives_resume(tmp_path):
    """R2-02: the completed-interval delta is checkpointed and restored."""
    scenario = _scenario_dict() | {"horizon_s": 1300}
    wiring = _wiring()
    wiring["events"] = [{"event_id": "split-700",
                         "event_type": "review_split",
                         "effective_sim_s": 700, "person_id": "p001"}]
    _run(tmp_path, wiring, max_ticks=3, name="part", scenario_dict=scenario)
    ckpt = json.loads((tmp_path / "part" / "checkpoint.json").read_text())
    assert ckpt["last_completed_delta_s"] == 100  # tick 600->700 was 100 s
    _run(tmp_path, wiring, resume_state=ckpt, name="part",
         scenario_dict=scenario)
    obs = _trace(tmp_path / "part", "observations")
    # the resumed run re-emits the obs at 700: the LAST one must still
    # report the 100 s interval that preceded it
    at700 = [o for o in obs if o["elapsed_s"] == 700]
    assert at700[-1]["observation_delta_s"] == 100


def test_message_tick_identity_aligned_across_split(tmp_path):
    """R3-04: the coordinator assigns tick ids — behavior_frames,
    observations, decisions and step_results share the same monotonic
    sequence even when a mid-interval event split changes dt."""
    scenario = _scenario_dict() | {"horizon_s": 1300}
    wiring = _wiring()
    wiring["events"] = [{"event_id": "split-700",
                         "event_type": "review_split",
                         "effective_sim_s": 700, "person_id": "p001"}]
    _run(tmp_path, wiring, name="ticks", scenario_dict=scenario)
    run_dir = tmp_path / "ticks"
    expected = list(range(5))
    for name in ("behavior_frames", "observations", "step_results"):
        ticks = [r["tick_id"] for r in _trace(run_dir, name)]
        assert ticks == expected, f"{name} ticks {ticks} != {expected}"
    batches = _trace(run_dir, "decision_batches")
    assert [b["tick_id"] for b in batches] == expected


def test_calendar_time_tracks_elapsed(tmp_path):
    """R2-02: calendar_time = calendar_start + elapsed in the declared tz."""
    from datetime import datetime
    _run(tmp_path, _wiring(), name="cal")
    obs = _trace(tmp_path / "cal", "observations")
    start = datetime.fromisoformat(obs[0]["calendar_time"])
    assert start.utcoffset().total_seconds() == 3600
    for o in obs[1:]:
        got = datetime.fromisoformat(o["calendar_time"])
        assert (got - start).total_seconds() == o["elapsed_s"], (
            f"elapsed_s={o['elapsed_s']} but calendar advanced "
            f"{(got - start).total_seconds()}")


def test_calendar_time_dst_transition(tmp_path):
    """Absolute elapsed seconds crossing the CET->CEST jump renders +02:00
    wall time (the skipped local hour is not fabricated)."""
    from datetime import datetime, timezone
    scenario = _scenario_dict() | {
        "horizon_s": 16 * 3600,
        "calendar_start": "2025-03-29T12:00:00+01:00"}  # DST jumps 03-30 02:00
    _run(tmp_path, _wiring(), name="dst", scenario_dict=scenario)
    obs = _trace(tmp_path / "dst", "observations")
    start_utc = datetime.fromisoformat(obs[0]["calendar_time"]).astimezone(
        timezone.utc)
    for o in obs:
        got = datetime.fromisoformat(o["calendar_time"])
        assert (got.astimezone(timezone.utc)
                - start_utc).total_seconds() == o["elapsed_s"]
    last = datetime.fromisoformat(obs[-1]["calendar_time"])
    assert last.utcoffset().total_seconds() == 7200  # CEST after the jump
    # last obs is emitted at the final tick start (57300 s): 11:00 UTC +
    # 15.9 h = 02:55 UTC = 04:55 CEST — an hour that wall-clock arithmetic
    # would have rendered as 03:55 +02:00
    assert (last.hour, last.minute) == (4, 55)


def test_seed_spec_replicate_id_passes_through(tmp_path):
    """R2-05: scenario.seed_spec.replicate_id reaches the policy when the
    wiring does not override it."""
    scenario = _scenario_dict()
    scenario["seed_spec"] = {"replicate_id": "review-r777", "base_seed": 41}
    wiring = _wiring()
    wiring.pop("seed_spec")
    _run(tmp_path, wiring, name="seed", scenario_dict=scenario)
    ckpt = json.loads((tmp_path / "seed" / "checkpoint.json").read_text())
    assert ckpt["resident_policy"]["replicate_id"] == "review-r777"
    # a different declared replicate produces an independent RNG stream
    scenario["seed_spec"] = {"replicate_id": "review-r778", "base_seed": 41}
    _run(tmp_path, wiring, name="seed2", scenario_dict=scenario)
    ckpt2 = json.loads((tmp_path / "seed2" / "checkpoint.json").read_text())
    assert ckpt2["resident_policy"]["replicate_id"] == "review-r778"


def test_policy_failure_surfaces_as_degraded(tmp_path):
    """R2-03 seam: a policy reporting coordinator_failures must not produce
    a clean 'completed' status — the run is marked degraded (default) or
    halts when configured."""
    from unittest.mock import patch

    class FailingPolicy:
        policy_kind = None
        coordinator_failures = [
            {"person_id": "p001", "reason_code": "as1_offer_exhausted:x",
             "event_id": "e1", "attempts": 3}]

        def reset(self, *a, **k): pass
        def advance(self, obs):
            from urban_energy.contracts import DecisionSchedule
            return DecisionSchedule(due_person_ids=[])
        async def decide(self, obs): raise AssertionError("unused")
        def snapshot(self): return {}
        def restore(self, s): pass
        def ingest_feedback(self, fb): pass

    status = _run(tmp_path, _wiring(), name="fail", policy=FailingPolicy())
    assert status["status"] == "degraded"
    assert "as1_offer_exhausted" in status["first_failure"]

    wiring_halt = _wiring() | {"on_policy_failure": "halt"}
    with pytest.raises(RuntimeError, match="as1_offer_exhausted"):
        _run(tmp_path, wiring_halt, name="halt",
             policy=FailingPolicy())


def test_paired_appliance_replay_couples_sensible_watts_and_meters_separately(tmp_path):
    import numpy as np

    from urban_energy.study.joint_thermal import Candidate, ReplaySource

    scenario = ScenarioConfig.model_validate(_scenario_dict()).model_copy(
        update={"horizon_s": 900})
    replay = {
        "ordinary": np.array([[100.0, 10.0, 1.0, 0.0]]),
        "shifted": np.array([[100.0, 60.0, 1.0, 0.0]]),
    }
    result = {}
    for variant in replay:
        run_dir = tmp_path / variant
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=_wiring(), run_dir=run_dir,
            config_dir=tmp_path, repo_root=REPO,
            behavior_source=ReplaySource(replay, {"h001": Candidate(variant, "none")}),
            trace_names={"step_results", "behavior_frames"}, checkpoint_interval_ticks=100,
        ))
        assert status["status"] == "completed"
        assert json.loads((run_dir / "checkpoint.json").read_text())["elapsed_s"] == 900
        assert {p.name for p in (run_dir / "trace").iterdir()} == {
            "step_results.jsonl", "behavior_frames.jsonl",
        }
        assert _trace(run_dir, "behavior_frames")[0]["households"][0]["non_hvac_sensible_gain_W"] == replay[variant][0, 1]
        result[variant] = _trace(run_dir, "step_results")[0]["households"][0]
    ordinary, shifted = result["ordinary"], result["shifted"]
    assert ordinary["non_hvac_electricity_kWh"] == shifted["non_hvac_electricity_kWh"]
    assert shifted["internal_and_solar_gain_W_avg"] - ordinary["internal_and_solar_gain_W_avg"] == 50
    assert ordinary["thermal_delivered_kWh"] - shifted["thermal_delivered_kWh"] == pytest.approx(50 / 12_000)
