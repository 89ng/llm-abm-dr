"""M5 <-> real AS1 closed loop: real EnergyAgent instances, scripted LLM.

Verifies, through ``run_closed_loop`` and the real vendored agent path
(``EnergyAgent.run`` -> ``SocietyAgent.forward`` -> ``comfort_dr_checkpoint``
-> injected hook -> ``pending_control_request`` -> ``as1_bridge`` ->
``Decision`` -> resolver -> physics -> feedback):

1. every hop with real objects (real ``EnergyAgent``/``Memory``/blocks —
   no SimpleNamespace stand-ins);
2. D15: for >= 2 real agentsV3 residents under the same cold observation,
   each agent's outbound comfort-decision dialog carries THAT resident's
   verbatim ``background_story`` and not the other's;
3. the sim clock: environment ``get_datetime`` corresponds to
   ``elapsed_s`` + ``scenario.calendar_start``, never wall clock;
4. snapshot -> restore -> continue yields identical subsequent decisions
   under the deterministic scripted transport;
5. strict persona matching: a profile id with no agentsV3 record fails
   at reset() with an error, not a skip.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import make_policy, run_closed_loop

REPO = Path(__file__).resolve().parents[2]
PERSONA_PATH = REPO / "data" / "local" / "raw" / "personas" / "agentsV3.json"
PERSONA_RECORDS = {
    str(r["id"]): r
    for r in json.loads(PERSONA_PATH.read_text(encoding="utf-8"))
}
BIO = {pid: r["background_story"] for pid, r in PERSONA_RECORDS.items()}

SETPOINT_DECISION = {
    "action_type": "request_local_setpoint",
    "requested_value": 21.0,
    "reason": "cold",
}


def _scenario() -> ScenarioConfig:
    """Two residents whose ids are the first two agentsV3 records."""
    return ScenarioConfig.model_validate({
        "schema_version": "0.1", "run_id": "it-as1", "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "horizon_s": 3600, "decision_check_s": 300,
        "physics_substep_s": 60, "thermal_model": "rc_1r1c",
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture", "resident_policy": "llm",
        "permissions": {
            "1": ["request_local_setpoint"],
            "2": ["request_local_setpoint"],
        },
        "households": [
            {"household_id": "h001", "building_id": "b001",
             "C_J_K": 1e7, "UA_W_K": 100.0, "initial_temperature_C": 18.4,
             "initial_target_C": 18.4, "heating_capacity_W": 3500.0,
             "heating_source": "heat_pump", "cop": 3.5,
             "parameter_source": "entirely_synthetic"},
            {"household_id": "h002", "building_id": "b001",
             "C_J_K": 1.2e7, "UA_W_K": 120.0, "initial_temperature_C": 18.1,
             "initial_target_C": 18.1, "heating_capacity_W": 3500.0,
             "heating_source": "heat_pump", "cop": 3.5,
             "parameter_source": "entirely_synthetic"},
        ],
        "persons": [
            {"person_id": "1", "household_id": "h001", "T_pref_C": 20.0,
             "comfort_low_C": 19.0, "comfort_high_C": 22.0},
            {"person_id": "2", "household_id": "h002", "T_pref_C": 21.0,
             "comfort_low_C": 19.5, "comfort_high_C": 23.0},
        ],
        "weather": {"outdoor_temperature_C": 0.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 1},
    })


def _wiring(**llm_overrides) -> dict:
    return {
        "policy": {
            "kind": "as1",
            "persona": {
                "path": str(PERSONA_PATH),
                "variant": "original",
                "on_missing": "error",
            },
            "llm": {
                "mode": "scripted",
                "mock_action": dict(SETPOINT_DECISION, **llm_overrides),
            },
        },
        "source": {"kind": "synthetic_constant", "occupants_present": 1,
                   "activity_code": "at_home_leisure"},
        # explicit per-person trigger event at t=0 so the comfort/DR
        # checkpoint is exercised deterministically on the first tick.
        "events": [
            {"event_id": f"cold-{pid}", "event_type": "comfort_breach",
             "effective_sim_s": 0, "person_id": pid}
            for pid in ("1", "2")
        ],
    }


def _trace(run_dir: Path, name: str) -> list[dict]:
    return [
        json.loads(line)
        for line in (run_dir / "trace" / f"{name}.jsonl")
        .read_text()
        .splitlines()
    ]


def test_as1_full_chain_through_real_agents(tmp_path):
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"
    run_dir = tmp_path / "r"

    # --- real objects, not stand-ins --------------------------------------
    from agentsociety_community.agents.citizens.cityagent.energyagent import (
        EnergyAgent,
    )
    from agentsociety.memory import Memory

    agents = policy._agents
    assert set(agents) == {"1", "2"}
    for pid, agent in agents.items():
        assert isinstance(agent, EnergyAgent)
        assert isinstance(agent.memory, Memory)
        # the real vendor checkpoint ran: pending request was consumed
        # (cleared after the bridge converted it to a Decision)
        pend = agent.memory.status._data.get("pending_control_request")
        assert pend == {}

    # --- decisions -> resolver -> physics ---------------------------------
    actions = _trace(run_dir, "actions")
    assert actions, "AS1 agents must emit at least one control decision"
    assert all(a["action_type"] == "request_local_setpoint" for a in actions)
    assert all(a["decision_status"] == "ready" for a in actions)
    steps = _trace(run_dir, "step_results")
    t_end = steps[-1]["next_state"]["households"]["h001"]["T_air_C"]
    assert t_end > 18.5, "applied 21.0C setpoint must move room temperature"
    fb = _trace(run_dir, "feedback")[-1]
    assert (
        fb["persons"][0]["comfort_state"]["continuous_discomfort_s"] > 0
        or fb["persons"][0]["comfort_state"]["occupied_cold_degree_hours"]
        is not None
    )
    outcomes = [o for a in _trace(run_dir, "decision_batches")
                for o in a.get("decisions", [])]
    assert outcomes, "decision_batches must carry the emitted decisions"

    # --- feedback returned into agent memory ------------------------------
    # last_action_outcome is written by ingest_feedback; presence of an
    # applied/rejected status proves the outcome made it back into the
    # AS1 loop's own memory.
    seen_outcome_status = set()
    for pid, agent in agents.items():
        outcome = agent.memory.status._data.get("last_action_outcome")
        if outcome:
            seen_outcome_status.add(outcome["status"])
    # at least one resident learned a resolver outcome back (accepted/
    # clipped/rejected are all resolver verdicts)
    assert seen_outcome_status <= {
        "accepted", "rejected", "clipped", "deferred", "duplicate"}
    assert seen_outcome_status

    # --- AS1 activity state advances in parallel (spec item f) ------------
    activity = policy._loop.run(policy.as1_activity())
    for pid, info in activity.items():
        assert info["is_at_home"] is True
        assert info["activity"], "agent plan must expose a current activity"
        # and the same fields are visible in memory.status
        assert agents[pid].memory.status._data.get("as1_activity")
        assert agents[pid].memory.status._data.get("is_at_home") is True
        # the real plan machinery ran: a plan exists (or completed)
        status_data = agents[pid].memory.status._data
        assert status_data.get("current_plan") or status_data.get(
            "plan_history"), "expected plan state after real forward()"
    policy.close()


def test_as1_persona_verbatim_per_agent(tmp_path):
    """D15: each outbound comfort dialog carries its own verbatim bio."""
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))

    comfort_calls = [
        r for r in policy.scripted_llm.requests
        if any("AS1_COMFORT_CONTROL_DECISION" in str(m["content"])
               for m in r["dialog"])
    ]
    seen = {r["agent"] for r in comfort_calls}
    assert seen == {"1", "2"}, (
        "both residents must have driven a real comfort-decision call")
    for r in comfort_calls:
        text = "\n".join(str(m["content"]) for m in r["dialog"])
        pid = r["agent"]
        assert BIO[pid] in text, (
            f"agent {pid}: outbound dialog lacks verbatim background_story")
        other = "2" if pid == "1" else "1"
        assert BIO[other] not in text, (
            f"agent {pid}: dialog leaks resident {other}'s biography")
    policy.close()


def test_as1_sim_clock_follows_elapsed_s(tmp_path):
    """get_datetime is driven by elapsed_s + calendar_start only."""
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))

    env = policy.environment
    # last advance ran at elapsed_s = last tick boundary (3300 of 3600)
    last_obs = _trace(tmp_path / "r", "observations")[-1]
    last_elapsed = int(last_obs["elapsed_s"])
    assert env.get_tick() == last_elapsed
    # calendar_start 08:00 + elapsed -> day 0, seconds-since-midnight
    expected_tod = 8 * 3600 + last_elapsed
    assert env.get_datetime() == (0, expected_tod)
    hh, mm, ss = (expected_tod // 3600, (expected_tod % 3600) // 60,
                  expected_tod % 60)
    assert env.get_datetime(format_time=True) == (
        0, f"{hh:02d}:{mm:02d}:{ss:02d}")
    # plan steps are stamped in sim ticks (seconds), not wall clock
    for agent in policy._agents.values():
        plan = agent.memory.status._data.get("current_plan") or {}
        for step in plan.get("steps", []):
            st = step.get("start_time")
            if st is not None:
                assert 0 <= st <= last_elapsed
    policy.close()


def test_as1_snapshot_restore_continues_identically(tmp_path):
    """snapshot -> restore -> continue: identical subsequent decisions."""
    from urban_energy.behavior.llm.as1_runtime import AS1ResidentPolicy
    from urban_energy.contracts import (
        CONTRACT_VERSION,
        ComfortReference,
        ComfortState,
        ObservationBatch,
        PersonObservation,
    )
    from urban_energy.contracts import ActionType

    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    assert isinstance(policy, AS1ResidentPolicy)
    profiles = {
        "persons": [{"person_id": "1"}, {"person_id": "2"}],
        "id_namespace": None,
    }
    policy.reset(profiles, {})
    snap = policy.snapshot()

    # same cold observation for both residents; an event forces a decision
    def obs(elapsed: int, tick: int, events: bool) -> ObservationBatch:
        return ObservationBatch(
            schema_version=CONTRACT_VERSION, run_id="it-as1",
            tick_id=tick, elapsed_s=elapsed,
            snapshot_id=f"it-as1:{tick}",
            observation_delta_s=0 if tick == 0 else 300,
            calendar_time=str(scenario.calendar_start),
            events=(
                [__import__("urban_energy.contracts", fromlist=["SimEvent"])
                 .SimEvent(event_id="e1", event_type="comfort_breach",
                           effective_sim_s=elapsed, person_id="1")]
                if events else []
            ),
            persons=[
                PersonObservation(
                    person_id="1", household_id="h001",
                    presence=True, indoor_temperature_C=17.0,
                    comfort_reference=ComfortReference(
                        low_C=19.0, high_C=22.0, source="test"),
                    comfort_state=ComfortState(
                        continuous_discomfort_s=2000, cold_excess_K=2.0),
                    requested_setpoint_C=17.0,
                    control_permissions=[
                        ActionType.REQUEST_LOCAL_SETPOINT,
                        ActionType.HOLD],
                ),
                PersonObservation(
                    person_id="2", household_id="h002",
                    presence=True, indoor_temperature_C=17.5,
                    comfort_reference=ComfortReference(
                        low_C=19.5, high_C=23.0, source="test"),
                    comfort_state=ComfortState(
                        continuous_discomfort_s=2000, cold_excess_K=2.0),
                    requested_setpoint_C=17.5,
                    control_permissions=[
                        ActionType.REQUEST_LOCAL_SETPOINT,
                        ActionType.HOLD],
                ),
            ],
        )

    async def drive(pol, start_tick: int) -> list[dict]:
        out = []
        for k in range(3):
            tick = start_tick + k
            o = obs(elapsed=3600 + tick * 300, tick=tick, events=(tick == 0))
            sched = pol.advance(o)
            due = [p for p in o.persons if p.person_id in sched.due_person_ids]
            if due:
                batch = await pol.decide(o.model_copy(
                    update={"persons": due}))
                out.extend(d.model_dump(mode="json")
                           for d in batch.decisions)
        return out

    original = asyncio.run(drive(policy, 0))

    # fresh policy restored from the snapshot taken BEFORE any decision
    policy2 = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    policy2.reset(profiles, {})
    policy2.restore(snap)
    restored = asyncio.run(drive(policy2, 0))

    assert original == restored
    assert original, "scripted run must have produced decisions"
    policy.close()
    policy2.close()


def test_as1_missing_persona_fails_loudly(tmp_path):
    """Strict ID matching: a person without a record is an error."""
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    with pytest.raises(Exception, match="(?i)persona"):
        policy.reset(
            {"persons": [{"person_id": "1"},
                         {"person_id": "no-such-resident"}]},
            {},
        )
    policy.close()
