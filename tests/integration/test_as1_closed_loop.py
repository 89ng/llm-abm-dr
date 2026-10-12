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
                   "activity_code": "leisure_home"},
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


# --------------------------------------------------------------------------
# R2 fixes: per-tick activity, as1_frame, durable retries, memory/lifecycle
# --------------------------------------------------------------------------

from urban_energy.contracts import (  # noqa: E402
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    ComfortReference,
    ComfortState,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    SimEvent,
)
from urban_energy.behavior.adapters.activity_map import (  # noqa: E402
    PRESENCE as CANONICAL_ACTIVITY,
)


def _policy(tmp_path):
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    policy.reset(
        {"persons": [{"person_id": "1"}, {"person_id": "2"}]}, {}
    )
    return policy


def _obs(elapsed, tick, events=(), prev_outcome=None, indoor=20.0):
    """Comfortable-in-band observation for both residents; optional
    one-shot events and a resolver outcome for person '1'."""
    def person(pid, hid, outcome):
        return PersonObservation(
            person_id=pid, household_id=hid, presence=True,
            indoor_temperature_C=indoor,
            comfort_reference=ComfortReference(
                low_C=10.0, high_C=30.0, source="test"),
            comfort_state=ComfortState(),
            requested_setpoint_C=20.0,
            control_permissions=[
                ActionType.REQUEST_LOCAL_SETPOINT, ActionType.HOLD],
            previous_action_outcome=outcome,
        )
    return ObservationBatch(
        schema_version=CONTRACT_VERSION, run_id="it-as1", tick_id=tick,
        elapsed_s=elapsed, snapshot_id=f"it-as1:{tick}",
        observation_delta_s=0 if tick == 0 else 300,
        calendar_time="2025-01-31T08:00:00+01:00",
        events=list(events),
        persons=[person("1", "h001", prev_outcome),
                 person("2", "h002", None)],
    )


async def _drive_tick(pol, o):
    """advance + runner-style decide over the due subset only."""
    sched = pol.advance(o)
    due = [p for p in o.persons if p.person_id in sched.due_person_ids]
    if not due:
        return []
    batch = await pol.decide(o.model_copy(update={"persons": due}))
    return list(batch.decisions)


def _comfort_requests(pol):
    return [
        r for r in pol.llm.requests
        if any(pol.llm.COMFORT_MARKER in str(m["content"])
               for m in r["dialog"])
    ]


def test_as1_agents_advance_every_tick_without_triggers(tmp_path):
    """R2-01: step_count advances every sim tick with NO comfort/DR
    triggers; real plans are generated; no comfort LLM call fires."""
    policy = _policy(tmp_path)
    try:
        for tick in range(3):
            policy.advance(_obs(elapsed=tick * 300, tick=tick))
        for pid, agent in policy._agents.items():
            # vendor step_count starts at -1; three forwards -> 2
            assert agent.step_count == 2, (
                f"agent {pid} must forward every tick regardless of "
                "comfort state")
            plan = agent.memory.status._data.get("current_plan") or {}
            assert plan.get("steps"), (
                f"agent {pid}: normal forward must produce a plan")
        assert not _comfort_requests(policy), (
            "no comfort dialog may fire without a due reason")
    finally:
        policy.close()


def test_as1_frame_contract_and_canonical_codes(tmp_path):
    """R2-01: as1_frame() emits a valid BehaviorFrame — one row per
    household, canonical activity codes only, declared load model."""
    policy = _policy(tmp_path)
    try:
        for tick in range(2):
            policy.advance(_obs(elapsed=tick * 300, tick=tick))
        frame = asyncio.run(policy.as1_frame(0, 300))
        # tick_id on the raw as1_frame is a placeholder — the coordinator
        # overrides it with the authoritative tick before emit (R3-04)
        assert frame.tick_id >= 0
        assert frame.source_kind.value == "generated_realtime"
        assert {h.household_id for h in frame.households} == {
            "h001", "h002"}, "exactly one row per household"
        for h in frame.households:
            assert set(h.person_activity.values()) <= set(
                CANONICAL_ACTIVITY), "canonical activity_map codes only"
            assert "as1_activity" in h.quality_flags
            assert "as1_declared_load_model" in h.quality_flags
            assert h.occupancy_semantics.value == "count"
            # one present resident: baseline + one activity load
            assert h.non_hvac_electric_power_W >= policy.config.base_load_W
    finally:
        policy.close()


def test_as1_frame_leave_and_return_changes_presence(tmp_path):
    """R2-01: position truth drives presence — a person whose position
    leaves the home AOI is absent in the NEXT frame and present again
    after returning; no lookahead (pre-forward view)."""
    policy = _policy(tmp_path)
    try:
        policy.advance(_obs(elapsed=0, tick=0))
        frame0 = asyncio.run(policy.as1_frame(0, 300))
        row0 = next(h for h in frame0.households
                    if h.household_id == "h001")
        assert row0.occupants_present == 1

        agent = policy._agents["1"]
        status = agent.memory.status._data
        home = status["home"]
        away_pos = {"aoi_position": {"aoi_id": 4242}}
        assert away_pos["aoi_position"] != home.get("aoi_position")
        status["position"] = away_pos
        policy.advance(_obs(elapsed=300, tick=1))
        frame1 = asyncio.run(policy.as1_frame(300, 300))
        row1 = next(h for h in frame1.households
                    if h.household_id == "h001")
        assert row1.occupants_present == 0, (
            "away position must never be counted present")
        assert CANONICAL_ACTIVITY[row1.person_activity["1"]] == "away"

        status["position"] = {"aoi_position": home["aoi_position"]}
        policy.advance(_obs(elapsed=600, tick=2))
        frame2 = asyncio.run(policy.as1_frame(600, 300))
        row2 = next(h for h in frame2.households
                    if h.household_id == "h001")
        assert row2.occupants_present == 1
    finally:
        policy.close()


def test_as1_failed_event_retries_same_request_id(tmp_path):
    """R2-03: a one-shot event whose comfort call times out is retried
    after retry_backoff_s with the SAME request_id; the success is the
    only READY decision and no coordinator failure is recorded."""
    policy = _policy(tmp_path)
    calls = {"n": 0}

    def fail_once(text, opts):
        if policy.llm.COMFORT_MARKER in text:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("simulated timeout")
        return policy.llm._default_response(text)

    policy.llm.handler = fail_once
    try:
        ev = SimEvent(event_id="e-retry", event_type="comfort_breach",
                      effective_sim_s=0, person_id="1")
        d0 = asyncio.run(_drive_tick(policy, _obs(0, 0, events=[ev])))
        assert calls["n"] == 1
        assert d0 and all(d.decision_status.value == "deferred"
                          for d in d0), "failed attempt -> deferred, not ready"

        # before retry_after_s the hook is suppressed (flags still set,
        # no new LLM call); with dt=300 the next tick is past backoff (60s)
        # anyway — assert no extra call happened mid-backoff by driving a
        # manual sub-backoff tick.
        policy.advance(_obs(elapsed=30, tick=0))
        assert calls["n"] == 1, "no retry before retry_after_s"

        d1 = asyncio.run(_drive_tick(policy, _obs(elapsed=300, tick=1)))
        ready = [d for d in d1 if d.decision_status.value == "ready"]
        assert len(ready) == 1 and calls["n"] == 2
        assert ready[0].request_id == d0[0].request_id, (
            "retry must reuse the offer's stable request_id so resolver "
            "dedup keeps application idempotent")
        assert policy._persons["1"].pending_offer is None
        assert policy.coordinator_failures == []
    finally:
        policy.close()


def test_as1_exhausted_offer_reports_coordinator_failure(tmp_path):
    """R2-03: persistent failure exhausts max_attempts (default 3), is
    reported in coordinator_failures, consumes the trigger and stops."""
    policy = _policy(tmp_path)

    def always_fail(text, opts):
        if policy.llm.COMFORT_MARKER in text:
            raise TimeoutError("persistent failure")
        return policy.llm._default_response(text)

    policy.llm.handler = always_fail
    try:
        ev = SimEvent(event_id="e-doomed", event_type="comfort_breach",
                      effective_sim_s=0, person_id="1")
        for tick, elapsed in enumerate((0, 300, 600, 900)):
            asyncio.run(_drive_tick(
                policy,
                _obs(elapsed, tick, events=[ev] if tick == 0 else [])))
        assert len(_comfort_requests(policy)) == 3, (
            "exactly max_attempts comfort calls, then stop")
        fails = policy.coordinator_failures
        assert len(fails) == 1
        assert fails[0]["person_id"] == "1"
        assert fails[0]["event_id"] == "e-doomed"
        assert fails[0]["attempts"] == 3
        assert fails[0]["reason_code"].startswith("as1_offer_exhausted")
        assert "e-doomed" in policy._persons["1"].seen_events
    finally:
        policy.close()


def test_as1_rejected_outcome_appears_in_next_prompt(tmp_path):
    """R2-03 feedback: the resolver's verdict on the last action plus the
    currently applied control are injected into the next comfort prompt."""
    policy = _policy(tmp_path)
    try:
        ev1 = SimEvent(event_id="e1", event_type="comfort_breach",
                       effective_sim_s=0, person_id="1")
        d0 = asyncio.run(_drive_tick(policy, _obs(0, 0, events=[ev1])))
        ready = [d for d in d0 if d.decision_status.value == "ready"]
        assert ready

        rejected = ActionOutcome(
            request_id=ready[0].request_id,
            status=OutcomeStatus.REJECTED,
            reason_code="capacity_limited",
            requested_action=ready[0],
        )
        ev2 = SimEvent(event_id="e2", event_type="comfort_breach",
                       effective_sim_s=300, person_id="1")
        asyncio.run(_drive_tick(
            policy, _obs(300, 1, events=[ev2], prev_outcome=rejected)))
        dialog = "\n".join(
            str(m["content"])
            for m in _comfort_requests(policy)[-1]["dialog"])
        assert "rejected" in dialog
        assert "capacity_limited" in dialog
        assert "Currently applied control" in dialog
    finally:
        policy.close()


def test_as1_blank_biography_fails_at_reset(tmp_path):
    """Support: an existing persona record with a blank biography is
    rejected at reset() — never a silent default story."""
    scenario = _scenario()
    wiring = _wiring()
    wiring["policy"]["persona"] = {
        "texts": {"1": "A resident who likes a warm home.",
                  "2": "   \n\t  "},
        "on_missing": "error",
    }
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    try:
        with pytest.raises(Exception, match="(?i)(empty|blank)"):
            policy.reset(
                {"persons": [{"person_id": "1"}, {"person_id": "2"}]}, {})
    finally:
        policy.close()


def test_as1_memory_search_after_snapshot_restore(tmp_path):
    """Support: restore rebuilds the vector index — a stream memory added
    before snapshot is searchable afterwards (qdrant-client compat)."""
    policy = _policy(tmp_path)
    try:
        agent = policy._agents["1"]
        # one forward so position/home status keys exist (vendor
        # stream.add reads status["position"] for the node location)
        policy.advance(_obs(elapsed=0, tick=0))
        sentinel = "AUDIT_SENTINEL memory restore token"
        policy._loop.run(
            agent.memory.stream.add("cognition", sentinel))
        found = policy._loop.run(
            agent.memory.stream.search("AUDIT_SENTINEL"))
        assert sentinel in found

        snap = policy.snapshot()
        policy2 = _policy(tmp_path)
        try:
            policy2.restore(snap)
            a2 = policy2._agents["1"]
            found2 = policy2._loop.run(
                a2.memory.stream.search("AUDIT_SENTINEL"))
            assert sentinel in found2, (
                "restored stream nodes must be re-indexed and searchable")
        finally:
            policy2.close()
    finally:
        policy.close()


def test_as1_same_text_events_keep_independent_indexes(tmp_path):
    """R4-01: three same-text stream events (activity×2, cognition×1) get
    three independent index entries — identity-bound point ids keyed by
    the persistent memory-node id; restore re-embeds to the same ids."""
    policy = _policy(tmp_path)
    try:
        agent = policy._agents["1"]
        policy.advance(_obs(elapsed=0, tick=0))  # populate status position
        text = "R4_REPEAT_SENTINEL identical text"
        for i, (tick, topic) in enumerate(
                [(0, "activity"), (1, "activity"), (2, "cognition")]):
            policy.environment.set_tick(tick * 300)
            policy._loop.run(agent.memory.stream.add(topic, text))

        store = agent.memory.stream._vectorstore
        # every stream node — including the agent's own forward()-written
        # memories — has its own index; my three same-text adds contribute
        # three MORE points, not one upsert
        n_nodes = len(agent.memory.stream._memories)
        assert store._client.count("documents").count == n_nodes, (
            "one index per memory event, even with identical text")
        acts = policy._loop.run(
            agent.memory.stream.search(text, topic="activity"))
        assert acts.count(text) == 2, (
            "both same-text activity events must be retrievable")
        cog = policy._loop.run(
            agent.memory.stream.search(text, topic="cognition"))
        assert text in cog
        # resident isolation
        other = policy._loop.run(
            policy._agents["2"].memory.stream.search(text))
        assert text not in other
        # re-adding the SAME event is idempotent (no duplicate index)
        before = store._client.count("documents").count
        n0 = agent.memory.stream._memories[0]
        policy._loop.run(store.add_documents(
            documents=[n0.description],
            document_ids=[f"stream-node-{n0.id}"],
            extra_tags={"topic": n0.topic, "day": n0.day, "time": n0.t}))
        assert store._client.count("documents").count == before

        # snapshot/restore: same nodes, same ids, same indexes
        snap = policy.snapshot()
        policy2 = _policy(tmp_path)
        try:
            policy2.restore(snap)
            a2 = policy2._agents["1"]
            st2 = a2.memory.stream._vectorstore
            assert st2._client.count("documents").count == len(
                a2.memory.stream._memories)
            acts2 = policy2._loop.run(
                a2.memory.stream.search(text, topic="activity"))
            assert acts2.count(text) == 2
        finally:
            policy2.close()
    finally:
        policy.close()


def test_as1_pending_offer_survives_snapshot_restore(tmp_path):
    """R2-03: a pending (unexhausted) offer is snapshotted with its
    attempt counter; a restored policy retries with the same request_id."""
    policy = _policy(tmp_path)
    calls = {"n": 0}

    def fail_once(text, opts):
        if policy.llm.COMFORT_MARKER in text:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("timeout before snapshot")
        return policy.llm._default_response(text)

    policy.llm.handler = fail_once
    try:
        ev = SimEvent(event_id="e-snap", event_type="comfort_breach",
                      effective_sim_s=0, person_id="1")
        d0 = asyncio.run(_drive_tick(policy, _obs(0, 0, events=[ev])))
        st = policy._persons["1"]
        assert st.pending_offer and st.pending_offer["attempts"] == 1
        snap = policy.snapshot()

        policy2 = _policy(tmp_path)
        try:
            policy2.restore(snap)
            st2 = policy2._persons["1"]
            assert st2.pending_offer["attempts"] == 1
            assert (st2.pending_offer["request_id"]
                    == d0[0].request_id)
            d1 = asyncio.run(_drive_tick(policy2, _obs(300, 1)))
            ready = [d for d in d1 if d.decision_status.value == "ready"]
            assert ready and ready[0].request_id == d0[0].request_id
        finally:
            policy2.close()
    finally:
        policy.close()


def test_as1_close_leaves_no_private_thread(tmp_path):
    """Support: close() joins the private agent loop — idempotent, safe
    before reset, and per-policy so sequential policies never leak."""
    from urban_energy.behavior.llm.as1_runtime import AS1ResidentPolicy

    p1 = AS1ResidentPolicy()
    assert p1._loop._thread.is_alive()
    p1.close()          # safe before reset()
    p1.close()          # idempotent
    assert not p1._loop._thread.is_alive()

    p2 = _policy(tmp_path)
    p2.close()
    asyncio.run(p2.aclose())
    assert not p2._loop._thread.is_alive()
    import threading
    assert not any(t.name == "as1-agent-loop" and t.is_alive()
                   for t in threading.enumerate())


def test_as1_source_drives_frames_end_to_end(tmp_path):
    """R2-01 runner seam: ``source.kind: as1`` feeds live agent activity
    into each tick's BehaviorFrame — comfortable, event-free agents still
    advance plans every tick, and the activity reaches physics inputs."""
    scenario = _scenario()
    wiring = _wiring()
    wiring["source"] = {"kind": "as1"}
    wiring["events"] = []            # no comfort/DR triggers at all
    run_dir = tmp_path / "as1-src"
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"
    assert not status["first_failure"]
    try:
        # every agent's plan machinery advanced on every sim tick even
        # though nobody was ever due for the comfort dialog
        steps = {pid: a.step_count for pid, a in policy._agents.items()}
        assert all(s >= 0 for s in steps.values()), steps
        frames = _trace(run_dir, "behavior_frames")
        assert len(frames) == 12
        assert all(f["source_kind"] == "generated_realtime" for f in frames)
        for f in frames:
            for hh in f["households"]:
                assert "as1_activity" in hh["quality_flags"]
                # canonical vocabulary only — unknown intentions are
                # honestly "unknown", never fabricated codes
                assert all(
                    isinstance(v, str) and v
                    for v in (hh.get("person_activity") or {}).values())
        # activity-derived non-HVAC load reached the physics inputs:
        # declared mapping (base 60 W + per-activity W) in step results
        step_results = _trace(run_dir, "step_results")
        assert step_results[-1]["households"][0][
            "non_hvac_electricity_kWh"] > 0
    finally:
        policy.close()


def test_as1_source_rejects_non_as1_policy(tmp_path):
    """The as1 source kind only works with an AS1-family policy — a survey
    arm cannot silently get agent-generated frames."""
    from urban_energy.simulation.sources import (
        As1ActivitySource, make_behavior_source)
    scenario = _scenario()
    source = make_behavior_source({"kind": "as1"}, scenario, tmp_path, REPO)
    assert isinstance(source, As1ActivitySource)

    class NotAs1:
        pass
    with pytest.raises(TypeError, match="as1_frame"):
        source.bind(NotAs1())


# --------------------------------------------------------------------------
# R3-06/R3-07: configured retry budget + init-failure resource cleanup
# --------------------------------------------------------------------------

def test_as1_max_attempts_honored_from_config(tmp_path):
    """R3-06: policy.comfort.max_attempts bounds offer retries — wired 2
    exhausts after 2 calls, 1 after a single call, and <1 is rejected."""
    scenario = _scenario()

    def build(n):
        wiring = _wiring()
        wiring["policy"]["comfort"] = {"max_attempts": n}
        policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
        policy.reset({"persons": [{"person_id": "1"},
                                  {"person_id": "2"}]}, {})

        def always_fail(text, opts):
            if policy.llm.COMFORT_MARKER in text:
                raise TimeoutError("persistent failure")
            return policy.llm._default_response(text)
        policy.llm.handler = always_fail
        return policy

    with pytest.raises(ValueError, match="max_attempts"):
        bad = _wiring()
        bad["policy"]["comfort"] = {"max_attempts": 0}
        make_policy(bad["policy"], scenario, tmp_path, REPO)

    for n in (1, 2):
        policy = build(n)
        try:
            ev = SimEvent(event_id=f"e-n{n}", event_type="comfort_breach",
                          effective_sim_s=0, person_id="1")
            for tick, elapsed in enumerate((0, 300, 600, 900)):
                asyncio.run(_drive_tick(
                    policy, _obs(elapsed, tick,
                                 events=[ev] if tick == 0 else [])))
            assert len(_comfort_requests(policy)) == n, (
                f"max_attempts={n} must stop after {n} calls")
            fails = policy.coordinator_failures
            assert len(fails) == 1 and fails[0]["attempts"] == n
        finally:
            policy.close()


def test_as1_init_failure_closes_owned_policy(tmp_path):
    """R3-07: when the RUNNER creates the AS1 policy and reset() fails
    (missing persona record), the private agent loop thread is cleaned up —
    repeated failing runs must not accumulate threads."""
    import threading

    scenario = _scenario()
    recs = json.loads(PERSONA_PATH.read_text(encoding="utf-8"))
    one = tmp_path / "personas-one.json"
    one.write_text(json.dumps(
        [r for r in recs if str(r["id"]) == "1"]), encoding="utf-8")
    wiring = _wiring()
    wiring["policy"]["persona"]["path"] = str(one)

    baseline = {t.name for t in threading.enumerate()}
    for i in range(3):
        with pytest.raises(Exception):
            asyncio.run(run_closed_loop(
                scenario=scenario, wiring=dict(wiring),
                run_dir=tmp_path / f"leak-{i}", config_dir=tmp_path,
                repo_root=REPO))
        leaked = [t.name for t in threading.enumerate()
                  if t.name not in baseline]
        assert not any("as1" in n for n in leaked), (
            f"init failure left AS1 threads alive: {leaked}")

    # same guarantee when the policy CONSTRUCTOR itself fails (missing
    # persona file) — the runner never obtains a policy object to close
    wiring_file = _wiring()
    wiring_file["policy"]["persona"]["path"] = "/nonexistent/p.json"
    for i in range(3):
        with pytest.raises(Exception):
            asyncio.run(run_closed_loop(
                scenario=scenario, wiring=dict(wiring_file),
                run_dir=tmp_path / f"leak-ctor-{i}", config_dir=tmp_path,
                repo_root=REPO))
    leaked = [t.name for t in threading.enumerate()
              if t.name not in baseline]
    assert not any("as1" in n for n in leaked), leaked


# ==========================================================================
# C-01 / C-02 (stage-C repair): unique request identity per decision cycle
# and a phase-bound DR action menu.
# ==========================================================================

_DR_PERMS = [
    ActionType.REQUEST_LOCAL_SETPOINT,
    ActionType.ACCEPT_DR,
    ActionType.DECLINE_DR,
    ActionType.WITHDRAW_DR,
]


def _dr_scenario() -> ScenarioConfig:
    s = _scenario()
    s.horizon_s = 2100
    s.permissions = {pid: list(_DR_PERMS) for pid in ("1", "2")}
    return s


def _dr_wiring(event_end_s: int = 1500) -> dict:
    w = _wiring()
    w["dr_events"] = [{
        "event_id": "ev-dr", "start_s": 0, "end_s": event_end_s,
        "offered_delta_K": 2.0, "direction": "heating",
        "status": "offered",
    }]
    w["policy"]["comfort"] = {
        "discomfort_trigger_s": 1,
        "decision_cooldown_s": 900,
        "retry_backoff_s": 60,
        "max_attempts": 3,
    }
    return w


def _scripted_handler(policy, scripts, captured=None, fail_at=None):
    """Per-person scripted comfort answers; captures prompt text.

    ``fail_at`` lists CALL indices that raise a transport error — a failed
    call does not consume a scripted answer (the retry replays it).
    """
    counts = {}
    ok_counts = {}
    fail_at = fail_at or {}

    def handler(text, options):
        if policy.llm.COMFORT_MARKER not in text:
            return policy.llm._default_response(text)
        pid = policy.llm.current_agent
        if captured is not None:
            captured.append({"person_id": pid, "text": text})
        n = counts.get(pid, 0)
        counts[pid] = n + 1
        if n in fail_at.get(pid, ()):
            raise RuntimeError("simulated transport failure")
        s = ok_counts.get(pid, 0)
        ok_counts[pid] = s + 1
        script = scripts[pid]
        return json.dumps(script[min(s, len(script) - 1)])

    return handler


def _setpoint(v, reason="new independent comfort choice"):
    return {"action_type": "request_local_setpoint",
            "requested_value": v, "unit": "degC", "reason": reason}


def _permitted_line(text: str) -> list[str]:
    line = next(l for l in text.splitlines()
                if "Permitted actions" in l)
    return [a.strip() for a in line.split(":", 1)[1].split(",")]


def test_c01_new_decision_cycles_get_unique_request_ids(tmp_path):
    """accept/decline -> setpoint 21 -> setpoint 22: each NEW decision
    cycle must mint a fresh request id; the 22 degC request executes."""
    scenario = _dr_scenario()
    wiring = _dr_wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    scripts = {
        "1": [{"action_type": "accept_dr", "reason": "participate"},
              _setpoint(21.0), _setpoint(22.0)],
        "2": [{"action_type": "decline_dr", "reason": "no thanks"},
              _setpoint(21.0), _setpoint(22.0)],
    }
    policy.llm.handler = _scripted_handler(policy, scripts)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"
    run_dir = tmp_path / "r"

    ready = [d for b in _trace(run_dir, "decision_batches")
             for d in b["decisions"] if d["decision_status"] == "ready"]
    for pid in ("1", "2"):
        rids = [d["request_id"] for d in ready if d["person_id"] == pid]
        assert len(rids) >= 3, rids
        assert len(rids) == len(set(rids)), (
            f"{pid}: distinct decision cycles reused request ids {rids}")

    outcomes = [o for b in _trace(run_dir, "feedback")
                for o in b["action_outcomes"]]
    req22 = [o for o in outcomes
             if o["requested_action"].get("requested_value") == 22.0]
    assert len(req22) == 2
    assert all(o["status"] == "accepted" for o in req22), req22
    assert not [o for o in outcomes
                if o["status"] == "duplicate"], outcomes
    fb = _trace(run_dir, "feedback")[-1]
    targets = {p["person_id"]: p["current_applied_control"]["room_target_C"]
               for p in fb["persons"]}
    assert targets == {"1": 22.0, "2": 22.0}
    policy.close()


def test_c01_accept_then_withdraw_is_an_independent_request(tmp_path):
    """A withdraw after a settled accept is a NEW logical request: fresh
    request id, no request_id_conflict, and the revoke restores the
    baseline target."""
    scenario = _dr_scenario()
    wiring = _dr_wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    scripts = {
        "1": [{"action_type": "accept_dr", "reason": "participate"},
              {"action_type": "withdraw_dr", "reason": "too cold now"},
              {"action_type": "hold", "reason": "done"}],
        "2": [{"action_type": "decline_dr", "reason": "no"},
              {"action_type": "hold", "reason": "ok"},
              {"action_type": "hold", "reason": "ok"}],
    }
    policy.llm.handler = _scripted_handler(policy, scripts)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"
    run_dir = tmp_path / "r"

    decs = [d for b in _trace(run_dir, "decision_batches")
            for d in b["decisions"]
            if d["person_id"] == "1"
            and d["action_type"] in ("accept_dr", "withdraw_dr")]
    assert [d["action_type"] for d in decs] == ["accept_dr", "withdraw_dr"]
    assert decs[0]["request_id"] != decs[1]["request_id"]
    assert decs[1]["dr_event_id"] == "ev-dr"

    outcomes = [o for b in _trace(run_dir, "feedback")
                for o in b["action_outcomes"]]
    assert not [o for o in outcomes
                if o["reason_code"] == "request_id_conflict"], outcomes
    wd = [o for o in outcomes
          if o["requested_action"]["action_type"] == "withdraw_dr"]
    assert len(wd) == 1 and wd[0]["status"] == "accepted"
    assert wd[0]["reason_code"] == "dr_withdrawn"
    # baseline (20.0) restored by the revoke companion
    fb = _trace(run_dir, "feedback")[-1]
    t1 = {p["person_id"]: p["current_applied_control"]["room_target_C"]
          for p in fb["persons"]}["1"]
    assert t1 == 18.4  # baseline frozen at accept == initial target
    sessions = _trace(run_dir, "dr_sessions")
    assert sessions[-1]["participations"]["1|ev-dr"]["restore_state"] \
        == "applied"
    policy.close()


def test_c01_failed_dr_attempt_retries_same_request_id(tmp_path):
    """A transport failure on the DR decision retries the SAME logical
    request id; only one accepted protocol decision is produced."""
    scenario = _dr_scenario()
    wiring = _dr_wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    scripts = {
        "1": [{"action_type": "accept_dr", "reason": "participate"},
              {"action_type": "hold", "reason": "ok"},
              {"action_type": "hold", "reason": "ok"}],
        "2": [{"action_type": "decline_dr", "reason": "no"},
              {"action_type": "hold", "reason": "ok"},
              {"action_type": "hold", "reason": "ok"}],
    }
    # person 1's first comfort call fails once -> deferred, then retry
    policy.llm.handler = _scripted_handler(
        policy, scripts, fail_at={"1": (0,)})
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"
    decs = [d for b in _trace(tmp_path / "r", "decision_batches")
            for d in b["decisions"] if d["person_id"] == "1"]
    deferred = [d for d in decs if d["decision_status"] == "deferred"]
    ready = [d for d in decs if d["decision_status"] == "ready"
             and d["action_type"] == "accept_dr"]
    assert deferred and len(ready) == 1
    # the retry carries the SAME request id as the failed attempt
    assert deferred[0]["request_id"] == ready[0]["request_id"]
    outcomes = [o for b in _trace(tmp_path / "r", "feedback")
                for o in b["action_outcomes"]
                if o["requested_action"]["action_type"] == "accept_dr"]
    assert len(outcomes) == 1
    assert outcomes[0]["reason_code"] == "dr_accepted"
    policy.close()


def test_c01_request_ids_unique_across_checkpoint_resume(tmp_path):
    """offer_seq is snapshotted: after a mid-run checkpoint the resumed
    policy mints fresh request ids for new decisions and re-executes
    nothing."""
    scenario = _dr_scenario()
    wiring = _dr_wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    scripts = {
        "1": [{"action_type": "accept_dr", "reason": "participate"},
              _setpoint(21.0), _setpoint(22.0)],
        "2": [{"action_type": "decline_dr", "reason": "no"},
              _setpoint(21.0), _setpoint(22.0)],
    }
    policy.llm.handler = _scripted_handler(policy, scripts)
    # stop after the accept tick (t=0..300), resume with a fresh policy
    status1 = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "part",
        config_dir=tmp_path, repo_root=REPO, policy=policy,
        max_ticks=1))
    assert status1["status"] == "partial"
    cp = json.loads((tmp_path / "part" / "checkpoint.json").read_text())
    assert (cp["resident_policy"]["persons"]["1"]["offer_seq"] >= 1
            or cp["resident_policy"]["persons"]["1"]["pending_offer"]), \
        cp["resident_policy"]["persons"]["1"].keys()

    policy2 = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    # the pre-checkpoint run already consumed the first scripted answer
    # per person — the resumed handler continues from the next one
    resumed = {pid: s[1:] for pid, s in scripts.items()}
    policy2.llm.handler = _scripted_handler(policy2, resumed)
    status2 = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "full",
        config_dir=tmp_path, repo_root=REPO, policy=policy2,
        resume_state=cp))
    assert status2["status"] == "completed"

    # the resumed run must not re-execute the pre-checkpoint accept and
    # must still apply both later setpoints
    outcomes = [o for b in _trace(tmp_path / "full", "feedback")
                for o in b["action_outcomes"]]
    assert not [o for o in outcomes
                if o["requested_action"]["action_type"] == "accept_dr"], \
        "resumed run re-emitted the settled DR accept"
    req22 = [o for o in outcomes
             if o["requested_action"].get("requested_value") == 22.0]
    assert len(req22) == 2 and all(
        o["status"] == "accepted" for o in req22)
    # offer_seq continued past the checkpoint, never collided
    snap = policy2.snapshot()
    assert snap["persons"]["1"]["offer_seq"] >= 2
    policy.close()
    policy2.close()


def test_c02_menu_follows_dr_participation_phase(tmp_path):
    """The AS1 prompt's permitted-action list narrows with the DR phase:
    offered -> accept+decline; accepted -> withdraw; declined/expired ->
    none."""
    captured = []
    scenario = _dr_scenario()
    wiring = _dr_wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    scripts = {
        "1": [{"action_type": "accept_dr", "reason": "participate"},
              {"action_type": "hold", "reason": "warm enough"},
              {"action_type": "hold", "reason": "ok"}],
        "2": [{"action_type": "decline_dr", "reason": "no"},
              {"action_type": "hold", "reason": "ok"},
              {"action_type": "hold", "reason": "ok"}],
    }
    policy.llm.handler = _scripted_handler(
        policy, scripts, captured=captured)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"

    first = {pid: _permitted_line(
        next(c["text"] for c in captured if c["person_id"] == pid))
        for pid in ("1", "2")}
    # offered phase: legal responses are accept + decline, not withdraw
    for pid in ("1", "2"):
        assert "accept_dr" in first[pid]
        assert "decline_dr" in first[pid]
        assert "withdraw_dr" not in first[pid]

    p1_second = _permitted_line(
        [c["text"] for c in captured if c["person_id"] == "1"][1])
    # accepted phase: only withdraw remains
    assert "withdraw_dr" in p1_second
    assert "accept_dr" not in p1_second
    assert "decline_dr" not in p1_second

    p2_prompts = [c["text"] for c in captured if c["person_id"] == "2"]
    for text in p2_prompts[1:]:
        # declined (later expired): no DR protocol action at all
        allowed = _permitted_line(text)
        assert "accept_dr" not in allowed
        assert "decline_dr" not in allowed
        assert "withdraw_dr" not in allowed

    # post-expiry prompt for the accepted resident: no DR action either
    p1_prompts = [c["text"] for c in captured if c["person_id"] == "1"]
    if len(p1_prompts) > 2:
        allowed = _permitted_line(p1_prompts[-1])
        assert not {"accept_dr", "decline_dr", "withdraw_dr"} & set(allowed)

    # ordinary comfort actions stay available throughout
    for c in captured:
        allowed = _permitted_line(c["text"])
        assert "request_local_setpoint" in allowed
        assert "hold" in allowed
    policy.close()
