"""Decision replay, memory isolation, direct dispatch and authority integration."""

from __future__ import annotations

import asyncio
import itertools
import json
from datetime import date

import pytest

from urban_energy.behavior.episodes import EpisodeMemoryStore
from urban_energy.comfort.evaluator import ComfortSegment
from urban_energy.contracts import (
    ActionType,
    Decision,
    DecisionBatch,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    ScenarioConfig,
)
from urban_energy.simulation.action_resolver import ActionResolverSkeleton
from urban_energy.simulation.runner import run_closed_loop


def scenario(hours=7):
    return ScenarioConfig.model_validate(
        {
            "run_id": "resident",
            "calendar_start": "2025-01-15T16:00:00+01:00",
            "horizon_s": int(hours * 3600),
            "decision_check_s": 900,
            "physics_substep_s": 300,
            "thermal_model": "rc_2r2c",
            "equipment_mode": "wcc_proportional_terminal",
            "behavior_source": "synthetic_fixture",
            "resident_policy": "llm",
            "permissions": {"p": ["request_local_setpoint", "accept_dr", "decline_dr", "withdraw_dr"]},
            "households": [
                {
                    "household_id": "h",
                    "C_J_K": 18e6,
                    "UA_W_K": 130,
                    "initial_temperature_C": 20,
                    "initial_mass_temperature_C": 20,
                    "initial_target_C": 21,
                    "heating_source": "heat_pump",
                    "cop": 3,
                    "heating_capacity_W": 5500,
                }
            ],
            "persons": [
                {
                    "person_id": "p",
                    "household_id": "h",
                    "T_pref_C": 21,
                    "comfort_low_C": 15,
                    "comfort_high_C": 24,
                }
            ],
            "weather": {"outdoor_temperature_C": -2, "solar_gain_W": 0},
        }
    )


def wiring(arm="V", **policy):
    return {
        "intervention": arm,
        "source": {"kind": "synthetic_constant", "occupants_present": 1},
        "policy": {"kind": "decision_only", **policy},
        "usual_evening_temp_C": {"h": 21.25},
        "household_overrides": {
            "h": {
                "r2c2_iso": {},
                "area_m2": 86,
                "emitter": {"ua_emitter_W_K": 215, "max_flow_kg_s": 0.09},
                "wcc": {"t_supply_ref_C": 45, "t_out_ref_C": 0},
                "terminal": {"room_feedback_alpha": 0.25},
            }
        },
    }


def run(directory, config, hours=7, **kwargs):
    return asyncio.run(
        run_closed_loop(
            scenario=scenario(hours),
            wiring=config,
            run_dir=directory,
            config_dir=directory,
            repo_root=directory,
            **kwargs,
        )
    )


def trace(directory, name):
    return [json.loads(s) for s in (directory / "trace" / f"{name}.jsonl").read_text().splitlines()]


def test_protocol_acceptance_memory_and_replay_resume(tmp_path):
    record = tmp_path / "record"
    config = wiring(
        llm={
            "mock_action": {
                "action_type": "accept_dr",
                "dr_event_id": "evening-2025-01-15",
                "requested_value": 1.5,
                "unit": "K",
                "reason": "A short pause works.",
            }
        }
    )
    status = run(record, config)
    assert status["status"] == "completed"
    (evening,) = trace(record, "episodes")
    assert evening["resident_action"] == "accept_dr"
    assert (
        evening["offered_delta_K"] == 2
        and evening["accepted_delta_K"] == evening["applied_delta_K"] == 1.5
    )
    assert evening["usual_evening_temp_C"] == 21.25
    actions = trace(record, "decision_batches")
    assert len(actions) == 28 and any(not b["decisions"] for b in actions)
    receipts = trace(record, "observations")[5]["persons"][0]["previous_action_outcomes"]
    assert len(receipts) == 2 and receipts[0]["applied_action"]["room_target_C"] == 19.5
    replay = wiring(kind="decision_replay", path=str(record / "trace/decision_batches.jsonl"))
    output = tmp_path / "resumed"
    assert run(output, replay, max_ticks=7)["status"] == "partial"
    cp = json.loads((output / "checkpoint.json").read_text())
    assert cp["episodes"]["pending"]
    assert run(output, replay, resume_state=cp)["status"] == "completed"
    for name in (
        "decision_batches",
        "canonical_outputs",
        "episodes",
        "validated_controls",
        "step_results",
        "feedback",
    ):
        assert (record / "trace" / f"{name}.jsonl").read_bytes() == (
            output / "trace" / f"{name}.jsonl"
        ).read_bytes()
    replay["household_overrides"]["h"]["area_m2"] = 110
    with pytest.raises(ValueError, match="diverged"):
        run(tmp_path / "divergence", replay)


def test_memory_minus_masks_prior_terminal_and_outcomes_without_changing_day_one(tmp_path):
    for enabled in (False, True):
        folder = tmp_path / str(enabled)
        run(folder, wiring(memory_enabled=enabled), hours=26)
        observations = trace(folder, "observations")
        next_day = next(o for o in observations if o["elapsed_s"] == 9 * 3600)["persons"][0]
        assert bool(next_day["dr_event"]) == enabled
        assert bool(next_day["previous_action_outcomes"]) == enabled
        assert bool(next_day["previous_action_outcome"]) == enabled
    for name in ("decision_batches", "canonical_outputs"):
        assert trace(tmp_path / "True", name) == trace(tmp_path / "False", name)


def test_t_equals_v_and_collective_authority(tmp_path):
    for arm in ("T", "V"):
        assert run(tmp_path / arm, wiring(arm, kind="survey_feedback_v0"))["status"] == "completed"
    for name in ("decision_batches", "canonical_outputs"):
        assert trace(tmp_path / "T", name) == trace(tmp_path / "V", name)
    config = wiring()
    config["heating_control"] = {"h": "Collective"}
    status = run(tmp_path / "collective", config)
    assert status["decision_counts"]["strict"] == 0
    assert all(
        o["persons"][0]["dr_event"] is None for o in trace(tmp_path / "collective", "observations")
    )


@pytest.mark.parametrize("arm", ["D_adaptive", "D_frozen"])
def test_direct_equipment_lock_exact_window(tmp_path, arm):
    baseline = tmp_path / "baseline"
    run(baseline, wiring("B"))
    config = wiring(arm)
    if arm == "D_frozen":
        config["policy"] = {
            "kind": "decision_replay",
            "path": str(baseline / "trace/decision_batches.jsonl"),
            "frozen_counterfactual": True,
        }
    run(tmp_path / arm, config)
    steps = trace(tmp_path / arm, "step_results")
    assert steps[:4] == trace(baseline, "step_results")[:4]
    assert all(s["households"][0]["heating_delivered_W_avg"] == 0 for s in steps[4:12])
    assert any(s["households"][0]["heating_delivered_W_avg"] > 0 for s in steps[12:])
    assert all(s["next_state"]["households"]["h"]["room_target_C"] == 21 for s in steps)
    assert all(o["persons"][0]["dr_event"] is None for o in trace(tmp_path / arm, "observations"))


def obs():
    acts = [ActionType.HOLD, ActionType.REQUEST_LOCAL_SETPOINT, ActionType.DEFER_APPLIANCE]
    p = PersonObservation.model_validate(
        {
            "person_id": "p",
            "household_id": "h",
            "indoor_temperature_C": 20,
            "presence": True,
            "comfort_reference": {"low_C": 19, "high_C": 23},
            "comfort_state": {},
            "control_permissions": acts,
            "control_capabilities": acts,
        }
    )
    return ObservationBatch(
        schema_version="0.1",
        run_id="r",
        tick_id=0,
        elapsed_s=0,
        snapshot_id="r:0",
        observation_delta_s=0,
        persons=[p],
    )


@pytest.mark.parametrize(
    "update",
    [
        {"household_id": "wrong"},
        {"valid_until_s": 0},
        {"requested_value": None},
        {"requested_value": float("nan")},
        {"requested_value": float("inf")},
        {"unit": None},
        {"unit": "K"},
        {"action_type": "defer_appliance"},
    ],
)
def test_reject_invalid_control(update):
    args = {
        "request_id": "r",
        "person_id": "p",
        "household_id": "h",
        "requested_value": 21,
        "unit": "degC",
        "action_type": "request_local_setpoint",
        "policy_kind": "llm",
        "decision_status": "ready",
    }
    args.update(update)
    decision = Decision.model_validate(args)
    batch = DecisionBatch(
        schema_version="0.1", run_id="r", tick_id=0, elapsed_s=0, snapshot_id="r:0", decisions=[decision]
    )
    controls, outcomes = ActionResolverSkeleton().resolve(batch, obs())
    assert not controls.household_controls and outcomes[0].status == OutcomeStatus.REJECTED


@pytest.mark.parametrize(("value", "status"), [(18, "right_censored_at_2300"), (20, "never_below_band")])
def test_episode_recovery_never_invents_zero(tmp_path, value, status):
    store = EpisodeMemoryStore(tmp_path / "episodes.jsonl")
    seg = ComfortSegment(
        household_id="h", dt_s=21600, local_start_s=17 * 3600, t_start_C=value, t_end_C=value
    )
    store.commit(date(2025, 1, 15), obs().persons, [seg], [])
    e = store.latest["p"]
    assert e.recovery_status == status and e.recovery_minutes_after_1900 is None


def test_episode_linear_crossing_requires_sustained_recovery(tmp_path):
    store = EpisodeMemoryStore(tmp_path / "episodes.jsonl")
    times = [(17, 20), (18, 18), (19, 18), (19.25, 19), (19.4, 19), (19.5, 18), (20.5, 20), (23, 20)]
    segments = [
        ComfortSegment(
            household_id="h",
            dt_s=(end - start) * 3600,
            local_start_s=start * 3600,
            t_start_C=x,
            t_end_C=y,
            persons_present={"p": True},
        )
        for (start, x), (end, y) in itertools.pairwise(times)
    ]
    store.commit(date(2025, 1, 15), obs().persons, segments, [])
    e = store.latest["p"]
    assert e.recovery_status == "observed" and e.recovery_minutes_after_1900 == pytest.approx(60)
    assert e.min_temp_time == "18:00" and e.minutes_below_comfort == pytest.approx(141)


def test_p1_plus_prior_discomfort_and_withdrawal_are_logit_costs():
    import math

    from urban_energy.behavior.survey_feedback.policy import SurveyFeedbackPolicy

    params = {"prior_discomfort_beta": 0.25, "prior_withdrawal_gamma": 0.5}
    policy = SurveyFeedbackPolicy(params)
    policy.reset([], {"base_seed": 0})
    policy.set_previous_evening("p", 2.0, True)
    assert policy.adjusted_dr_probability("p", 0.5) == pytest.approx(1 / (1 + math.e))
    assert policy.adjusted_dr_probability("q", 0.5) == 0.5
    restored = SurveyFeedbackPolicy()
    restored.restore(policy.snapshot())
    assert restored.adjusted_dr_probability("p", 0.5) == policy.adjusted_dr_probability("p", 0.5)
    assert all(restored.adjusted_dr_probability("p", v) == v for v in (0.0, 1.0))


def test_decision_cli_and_network_free_replay(tmp_path, monkeypatch):
    import httpx
    import yaml

    from urban_energy.simulation.cli import run_offline

    config = tmp_path / "experiment.yaml"

    def execute(kind, policy):
        data = scenario(3).model_dump(mode="json")
        data.update(run_id=kind, resident_policy=kind)
        config.write_text(
            yaml.safe_dump({"scenario": data, "closed_loop": policy, "outputs_dir": str(tmp_path)})
        )
        assert run_offline(str(config)) == 0
        return tmp_path / kind / "trace"

    recorded = execute("decision_only", wiring())

    def no_client(*args, **kwargs):
        pytest.fail("replay constructed an HTTP client")

    monkeypatch.setattr(httpx, "AsyncClient", no_client)
    replayed = execute(
        "decision_replay", wiring(kind="decision_replay", path=str(recorded / "decision_batches.jsonl"))
    )
    assert (recorded / "canonical_outputs.jsonl").read_bytes() == (
        replayed / "canonical_outputs.jsonl"
    ).read_bytes()


def test_consent_and_equipment_intersection(tmp_path):
    for consent in (False, True):
        config = wiring(
            {"arm": "A", "consented_devices": {"h": ["heating", "dishwasher"] if consent else []}}
        )
        folder = tmp_path / str(consent)
        run(folder, config, hours=2)
        obs_at_offer = trace(folder, "observations")[4]
        assert bool(obs_at_offer["persons"][0]["dr_event"]) == consent
        assert bool(obs_at_offer["events"]) == consent
        if consent:
            message = obs_at_offer["events"][0]["payload"]["message"]
            assert "heating" in message and "appliances" not in message and "dishwasher" not in message
