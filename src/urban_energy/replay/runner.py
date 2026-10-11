"""Minimal deterministic closed-loop runner for replay tests.

This is a *fixture coordinator* (not the M5 coordinator): it executes the
contract order 1-7 over a ``BehaviorSource``, a ``ResidentPolicy``, the
``FixtureResolver`` and the ``FixtureThermalBackend``, emitting the same
contract messages.  It exists to prove transport equivalence (D08), action
idempotence and the feedback path end-to-end without external services.

``composed_run`` is the wiring example for the stage-1 combination:
``archived_trace`` (or the 15-min adapter) supplies activity/load while an
injected ``ResidentPolicy`` (M4 ``survey_feedback_v0`` when delivered; the
placeholder here is ``ScriptedFeedbackPolicy``) produces live controls.  M3
does not ship a second feedback policy -- this function accepts any object
implementing ``contracts.ResidentPolicy``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    AppliedControl,
    BehaviorFrame,
    ComfortReference,
    ComfortState,
    DecisionBatch,
    DecisionSchedule,
    FeedbackBatch,
    FeedbackPerson,
    ObservationBatch,
    PersonObservation,
    ScenarioConfig,
    StepResult,
)
from .collector import FrameCollector
from .fixture_backend import FixtureResolver, FixtureThermalBackend


@dataclass
class LoopResult:
    frames: list[BehaviorFrame]
    step_results: list[StepResult]
    decisions: list[DecisionBatch]
    feedback: list[FeedbackBatch]
    observations: list[ObservationBatch]


def _build_observation(
    scenario: ScenarioConfig,
    backend: FixtureThermalBackend,
    frame: BehaviorFrame,
    snapshot_id: str,
    prev_snapshot_id: str | None,
    delta_s: int,
    last_outcomes: dict[str, ActionOutcome],
    tick: int,
) -> ObservationBatch:
    beh = {h.household_id: h for h in frame.households}
    persons: list[PersonObservation] = []
    for p in scenario.persons:
        hh = next(h for h in scenario.households
                  if h.household_id == p.household_id)
        b = beh.get(p.household_id)
        st = backend.states[p.household_id]
        perms = scenario.permissions.get(p.person_id, [])
        persons.append(PersonObservation(
            person_id=p.person_id, household_id=p.household_id,
            building_id=hh.building_id,
            current_activity=b.activity_code if b else None,
            presence=(b.household_occupied if b else None),
            indoor_temperature_C=st.T_air_C,
            comfort_reference=ComfortReference(
                low_C=p.comfort_low_C if p.comfort_low_C is not None else 0.0,
                high_C=p.comfort_high_C if p.comfort_high_C is not None else 0.0,
                source=p.trait_source or "scenario"),
            comfort_state=ComfortState(),
            requested_setpoint_C=st.target_C,
            current_applied_control=AppliedControl(room_target_C=st.target_C),
            previous_action_outcome=last_outcomes.get(p.person_id),
            control_capabilities=perms,
            control_permissions=perms,
        ))
    return ObservationBatch(
        schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
        tick_id=tick, elapsed_s=frame.elapsed_s, snapshot_id=snapshot_id,
        previous_snapshot_id=prev_snapshot_id,
        observation_delta_s=delta_s,
        calendar_time=scenario.calendar_start,
        events=[], persons=persons)


async def run_fixture_loop(
    scenario: ScenarioConfig,
    source: Any,
    policy: Any,
    resolver: FixtureResolver | None = None,
    backend: FixtureThermalBackend | None = None,
) -> LoopResult:
    """Closed loop over ``scenario.horizon_s`` at ``decision_check_s`` steps.

    ``source`` must implement ``contracts.BehaviorSource``; ``policy`` must
    implement ``contracts.ResidentPolicy``.  ``scripted_feedback`` is the
    deterministic test policy shipped by M3; a real M4 policy can be
    injected unchanged (see ``composed_run``).
    """
    resolver = resolver or FixtureResolver(dict(scenario.permissions))
    backend = backend or FixtureThermalBackend(list(scenario.households))
    dt = scenario.decision_check_s
    horizon = scenario.horizon_s
    out = LoopResult(frames=[], step_results=[], decisions=[],
                     feedback=[], observations=[])
    last_outcomes: dict[str, ActionOutcome] = {}
    prev_snapshot: str | None = None
    tick = 0
    while tick * dt < horizon:
        frame = await source.frame(tick * dt, dt)
        out.frames.append(frame)
        snapshot_id = f"{scenario.run_id}:{tick}"
        obs = _build_observation(scenario, backend, frame, snapshot_id,
                                 prev_snapshot, 0 if tick == 0 else dt,
                                 last_outcomes, tick)
        out.observations.append(obs)
        schedule: DecisionSchedule = policy.advance(obs)
        dbatch = await policy.decide(obs)
        out.decisions.append(dbatch)
        controls, outcomes = resolver.resolve(dbatch, obs, None, None)
        result = backend.step(None, dt, scenario.weather, frame, controls)
        out.step_results.append(result)
        last_outcomes = {o.requested_action.person_id: o
                         for o in outcomes}
        fb = FeedbackBatch(
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick + 1, elapsed_s=(tick + 1) * dt,
            snapshot_id=f"{scenario.run_id}:{tick + 1}",
            action_outcomes=outcomes,
            persons=[FeedbackPerson(
                person_id=p.person_id, household_id=p.household_id,
                indoor_temperature_C=backend.states[p.household_id].T_air_C,
                comfort_reference=ComfortReference(
                    low_C=p.comfort_low_C or 0.0,
                    high_C=p.comfort_high_C or 0.0,
                    source=p.trait_source or "scenario"),
                comfort_state=ComfortState(),
                current_applied_control=AppliedControl(
                    room_target_C=backend.states[p.household_id].target_C),
            ) for p in scenario.persons])
        policy.ingest_feedback(fb)
        out.feedback.append(fb)
        prev_snapshot = snapshot_id
        tick += 1
    return out


async def composed_run(
    scenario: ScenarioConfig,
    archived_source: Any,
    resident_policy: Any,
) -> LoopResult:
    """Stage-1 wiring example: archived activity/load + live policy.

    ``resident_policy`` is injected so that M4's ``survey_feedback_v0`` plugs
    in unchanged; for M3-only tests use ``ScriptedFeedbackPolicy``.  The
    fixture resolver/backend stand in for M2/M5 components and are marked in
    every StepResult via ``fixture_calculation``.
    """
    if resident_policy is None:
        raise ValueError(
            "composed_run requires a ResidentPolicy implementation "
            "(e.g. M4 survey_feedback_v0 or ScriptedFeedbackPolicy); "
            "archived traces alone do not produce control feedback")
    return await run_fixture_loop(scenario, archived_source, resident_policy)
