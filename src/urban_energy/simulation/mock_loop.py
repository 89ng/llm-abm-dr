"""M0 plumbing smoke: a tiny deterministic offline run.

This is NOT the real coordinator or physics backend. It exists so that M0 can
prove the CLI, config resolution, contract serde and run-directory machinery
work end to end without any external service. The placeholder physics is the
documented analytic 1R1C update with ideal tracking only; M2 delivers the real
backend and M5 the real coordinator.
"""
from __future__ import annotations

import json
import math
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ..config import load_config, resolve_path
from ..contracts import (
    CONTRACT_VERSION,
    J_PER_KWH,
    ActionOutcome,
    AppliedAction,
    AppliedControl,
    BehaviorFrame,
    BuildingNextState,
    CarrierEnergy,
    ComfortReference,
    ComfortState,
    Decision,
    DecisionBatch,
    EquipmentMode,
    FeedbackBatch,
    FeedbackPerson,
    HouseholdBehavior,
    HouseholdControl,
    HouseholdNextState,
    HouseholdStepResult,
    NextState,
    ObservationBatch,
    OccupancySemantics,
    OutcomeStatus,
    PersonObservation,
    ScenarioConfig,
    SourceKind,
    StepResult,
    ValidatedAction,
    ValidatedControls,
    PolicyKind,
    ActionType,
    DecisionStatus,
)

MOCK_PHYSICS_NOTE = (
    "placeholder analytic 1R1C + ideal_room_tracking for plumbing test only; "
    "replaced by M2 backend in the integrated build"
)


def _analytic_step(T: float, T_out: float, gains_W: float, heat_W: float,
                   UA: float, C: float, dt: float) -> float:
    """Exact update of C dT/dt = UA(T_out - T) + gains + heat on constant inputs."""
    a = UA / C
    b = (UA * T_out + gains_W + heat_W) / C
    if a == 0.0:
        return T + (b / 1.0) * dt if b else T
    T_inf = b / a
    return T_inf + (T - T_inf) * math.exp(-a * dt)


def run_mock(config_path: str, out_root: Path | None = None) -> int:
    cfg = load_config(config_path)
    config_dir = Path(cfg["__config_dir__"])
    scenario_raw = cfg.get("scenario", cfg)
    scenario = ScenarioConfig.model_validate(scenario_raw)

    outputs_cfg = cfg.get("outputs_dir", "@root/outputs")
    out_base = out_root or resolve_path(outputs_cfg, config_dir)
    run_dir = out_base / scenario.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_dir = run_dir / "trace"
    trace_dir.mkdir(exist_ok=True)

    log_path = run_dir / "run.log"
    log_lines: list[str] = []

    def log(msg: str) -> None:
        line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
        log_lines.append(line)
        print(line)

    log(f"mock run start run_id={scenario.run_id} contract={CONTRACT_VERSION}")
    log(f"config={cfg['__config_path__']} repo_root={cfg['__repo_root__']}")

    t0_wall = time.time()
    tick = 0
    elapsed = 0
    T = {h.household_id: h.initial_temperature_C for h in scenario.households}
    target = {
        h.household_id: (h.initial_target_C if h.initial_target_C is not None else 20.0)
        for h in scenario.households
    }
    cum_thermal: dict[str, float] = {h.household_id: 0.0 for h in scenario.households}
    T_out = scenario.weather.outdoor_temperature_C or 0.0
    solar = scenario.weather.solar_gain_W or 0.0
    non_hvac_W = 200.0  # fictional fixture load, per contract example
    people_gain_W = 90.0

    frames_f = open(trace_dir / "behavior_frames.jsonl", "w", encoding="utf-8")
    decisions_f = open(trace_dir / "decisions.jsonl", "w", encoding="utf-8")
    steps_f = open(trace_dir / "step_results.jsonl", "w", encoding="utf-8")
    feedback_f = open(trace_dir / "feedback.jsonl", "w", encoding="utf-8")

    scripted_done = False
    prev_snapshot: str | None = None

    while elapsed < scenario.horizon_s:
        dt = scenario.decision_check_s
        snapshot_id = f"{scenario.run_id}:{tick}"

        frame = BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick, elapsed_s=elapsed, dt_s=dt,
            source_kind=SourceKind.SYNTHETIC_FIXTURE,
            source_run_id="mock-loop",
            households=[
                HouseholdBehavior(
                    household_id=h.household_id, building_id=h.building_id,
                    occupants_present=1, occupants_sleeping=0,
                    occupancy_semantics=OccupancySemantics.COUNT,
                    non_hvac_electric_power_W=non_hvac_W,
                    authoritative_power="aggregate",
                    activity_code="at_home_leisure",
                    quality_flags=[], mapping_provenance="mock placeholder",
                ) for h in scenario.households
            ],
        )
        frames_f.write(frame.model_dump_json() + "\n")

        # scripted_feedback placeholder policy: one bounded +0.5K request when cold
        decisions: list[Decision] = []
        for p in scenario.persons:
            h = next(x for x in scenario.households if x.household_id == p.household_id)
            if (
                not scripted_done
                and p.comfort_low_C is not None
                and T[h.household_id] < p.comfort_low_C
            ):
                decisions.append(Decision(
                    request_id=f"decision-{p.person_id}-{tick:04d}",
                    person_id=p.person_id, household_id=p.household_id,
                    action_type=ActionType.REQUEST_LOCAL_SETPOINT,
                    requested_value=target[h.household_id] + 0.5, unit="degC",
                    effective_from_s=elapsed, valid_until_s=elapsed + 1800,
                    reason_code="cold_discomfort",
                    policy_kind=PolicyKind.SCRIPTED_FEEDBACK,
                    decision_status=DecisionStatus.READY,
                ))
        dbatch = DecisionBatch(
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick, elapsed_s=elapsed, snapshot_id=snapshot_id,
            decisions=decisions,
        )
        decisions_f.write(dbatch.model_dump_json() + "\n")

        # placeholder resolver: apply authorized local setpoints
        outcomes: list[ActionOutcome] = []
        hh_controls: list[HouseholdControl] = []
        for d in decisions:
            allowed = d.action_type in scenario.permissions.get(d.person_id, [])
            if allowed:
                target[d.household_id] = d.requested_value  # type: ignore[assignment]
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.ACCEPTED,
                    reason_code="authorized_local_target",
                    requested_action=d,
                    validated_action=ValidatedAction(
                        action_type=d.action_type, value=d.requested_value, unit=d.unit),
                    applied_action=AppliedAction(
                        household_id=d.household_id, room_target_C=d.requested_value,
                        effective_from_s=d.effective_from_s, valid_until_s=d.valid_until_s),
                    resolver_version="mock-0.1",
                    permission_rule="mock_local_owner",
                ))
                scripted_done = True
            else:
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.REJECTED,
                    reason_code="no_permission", requested_action=d,
                    resolver_version="mock-0.1",
                ))
        for h in scenario.households:
            hh_controls.append(HouseholdControl(
                household_id=h.household_id, room_target_C=target[h.household_id],
            ))
        ValidatedControls(  # constructed for contract completeness
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick, elapsed_s=elapsed, snapshot_id=snapshot_id,
            household_controls=hh_controls, outcomes=outcomes,
        )

        # placeholder physics: ideal tracking capped at capacity
        hh_results: list[HouseholdStepResult] = []
        next_households: dict[str, HouseholdNextState] = {}
        for h in scenario.households:
            T_start = T[h.household_id]
            gains = solar + non_hvac_W * 0.9 + people_gain_W
            cap = h.heating_capacity_W or 0.0
            # constant heat Q such that the analytic update ends exactly at tgt
            a = h.UA_W_K / h.C_J_K
            tgt = target[h.household_id]
            if a > 0:
                decay = math.exp(-a * dt)
                T_inf_req = (tgt - T_start * decay) / (1.0 - decay)
                heat_required = T_inf_req * h.UA_W_K - h.UA_W_K * T_out - gains
            else:
                heat_required = (tgt - T_start) * h.C_J_K / dt - gains - h.UA_W_K * (T_out - T_start)
            heat = max(0.0, min(heat_required, cap))
            T_end = _analytic_step(T_start, T_out, gains, heat, h.UA_W_K, h.C_J_K, dt)
            thermal_kwh = heat * dt / J_PER_KWH
            cum_thermal[h.household_id] += thermal_kwh
            cop = h.cop or 1.0
            hh_results.append(HouseholdStepResult(
                household_id=h.household_id,
                temperature_start_C=T_start, temperature_end_C=T_end,
                heating_delivered_W_avg=heat, cooling_removed_W_avg=0.0,
                internal_and_solar_gain_W_avg=gains,
                envelope_heat_W_avg=h.UA_W_K * (T_out - (T_start + T_end) / 2),
                thermal_delivered_kWh=thermal_kwh,
                hvac_final_energy_kWh=CarrierEnergy(electricity=thermal_kwh / cop),
                non_hvac_electricity_kWh=non_hvac_W * dt / J_PER_KWH,
                storage_change_J=h.C_J_K * (T_end - T_start),
                energy_balance_residual_J=None,
                capacity_limited=heat >= cap and T_end < tgt - 1e-9,
                unmet_target_K_end=max(0.0, tgt - T_end),
            ))
            next_households[h.household_id] = HouseholdNextState(
                T_air_C=T_end, T_mass_C=None,
                equipment_mode=EquipmentMode.IDEAL_ROOM_TRACKING,
                terminal_latch=None, room_target_C=tgt,
            )
            T[h.household_id] = T_end

        step = StepResult(
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick, elapsed_s=elapsed, dt_s=dt,
            interval_end_s=elapsed + dt,
            households=hh_results, action_outcomes=outcomes,
            next_state=NextState(
                elapsed_s=elapsed + dt,
                households=next_households,
                buildings={
                    h.building_id: BuildingNextState(heating_capacity_W=h.heating_capacity_W)
                    for h in scenario.households if h.building_id
                },
                cumulative_thermal_delivered_kWh=sum(cum_thermal.values()),
            ),
            fixture_calculation=MOCK_PHYSICS_NOTE,
        )
        steps_f.write(step.model_dump_json() + "\n")

        fb = FeedbackBatch(
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick + 1, elapsed_s=elapsed + dt,
            snapshot_id=f"{scenario.run_id}:{tick + 1}",
            action_outcomes=outcomes,
            persons=[
                FeedbackPerson(
                    person_id=p.person_id, household_id=p.household_id,
                    indoor_temperature_C=T[p.household_id],
                    comfort_reference=ComfortReference(
                        low_C=p.comfort_low_C or 0.0,
                        high_C=p.comfort_high_C or 0.0,
                        source=p.trait_source or "mock"),
                    comfort_state=ComfortState(),
                    current_applied_control=AppliedControl(
                        room_target_C=target[p.household_id]),
                ) for p in scenario.persons
            ],
            events=[],
        )
        feedback_f.write(fb.model_dump_json() + "\n")

        ObservationBatch(  # frozen observation for this tick, contract check
            schema_version=CONTRACT_VERSION, run_id=scenario.run_id,
            tick_id=tick, elapsed_s=elapsed, snapshot_id=snapshot_id,
            previous_snapshot_id=prev_snapshot, observation_delta_s=0 if tick == 0 else dt,
            calendar_time=scenario.calendar_start,
            events=[], persons=[
                PersonObservation(
                    person_id=p.person_id, household_id=p.household_id,
                    building_id=next((h.building_id for h in scenario.households
                                    if h.household_id == p.household_id), None),
                    current_activity="at_home_leisure", presence=True,
                    indoor_temperature_C=hh_results[
                        [h.household_id for h in scenario.households].index(p.household_id)
                    ].temperature_start_C,
                    comfort_reference=ComfortReference(
                        low_C=p.comfort_low_C or 0.0, high_C=p.comfort_high_C or 0.0,
                        source=p.trait_source or "mock"),
                    comfort_state=ComfortState(),
                    requested_setpoint_C=target[p.household_id],
                    current_applied_control=AppliedControl(room_target_C=target[p.household_id]),
                    control_capabilities=scenario.permissions.get(p.person_id, []),
                    control_permissions=scenario.permissions.get(p.person_id, []),
                ) for p in scenario.persons
            ],
        )
        prev_snapshot = snapshot_id
        tick += 1
        elapsed += dt

    for fh in (frames_f, decisions_f, steps_f, feedback_f):
        fh.close()

    wall = time.time() - t0_wall
    manifest = {
        "run_id": scenario.run_id,
        "contract_version": CONTRACT_VERSION,
        "mode": "offline-mock",
        "physics": MOCK_PHYSICS_NOTE,
        "ticks": tick,
        "horizon_s": scenario.horizon_s,
        "decision_check_s": scenario.decision_check_s,
        "config_path": cfg["__config_path__"],
        "repo_root": cfg["__repo_root__"],
        "started_utc": datetime.fromtimestamp(t0_wall, tz=timezone.utc).isoformat(),
        "wall_seconds": wall,
        "python": platform.python_version(),
        "executable": sys.executable,
        "pid": None,
        "contains_secrets": False,
        "note": "M0 plumbing smoke; not a scientific result",
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (run_dir / "status.json").write_text(json.dumps(
        {"run_id": scenario.run_id, "status": "completed", "ticks": tick,
         "wall_seconds": wall}, indent=2), encoding="utf-8")
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    print(f"mock run completed: {tick} ticks in {wall:.2f}s -> {run_dir}")
    return 0
