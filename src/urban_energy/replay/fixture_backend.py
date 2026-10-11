"""Fixture-only resolver + thermal backend for replay/closed-loop tests.

These are *deterministic test doubles* on the contract path -- NOT the M2
physics backend and NOT the M5 coordinator resolver.  They exist so M3 can
prove transport equivalence, watermark semantics, action idempotence and
feedback delivery without paid APIs or the real physics.  Any scientific
claim must rerun with the real components (I01/I05).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    AppliedAction,
    BehaviorFrame,
    CarrierEnergy,
    DecisionBatch,
    EquipmentMode,
    HouseholdControl,
    HouseholdNextState,
    HouseholdStepResult,
    NextState,
    OutcomeStatus,
    ScenarioHousehold,
    StepResult,
    ValidatedAction,
    ValidatedControls,
)

RESOLVER_VERSION = "fixture-resolver-0.1"
FIXTURE_PHYSICS_NOTE = ("fixture analytic 1R1C; replaced by the M2 backend "
                        "in integrated runs")


def _analytic_step(T: float, T_out: float, gains_W: float, heat_W: float,
                   UA: float, C: float, dt: float) -> float:
    a = UA / C
    b = (UA * T_out + gains_W + heat_W) / C
    if a == 0.0:
        return T + b * dt
    T_inf = b / a
    return T_inf + (T - T_inf) * math.exp(-a * dt)


class FixtureResolver:
    """Deterministic permission/capability resolution.

    Rules (stable, request-order independent):
    - sort decisions by request_id before evaluation;
    - ``duplicate`` when a request_id was already resolved;
    - ``rejected`` when the action is not in the person's permissions or the
      household's capabilities;
    - ``clipped``/``accepted`` for setpoint requests bounded to
      [min_setpoint_C, max_setpoint_C];
    - same-household conflicts: the lexicographically largest request_id
      wins the effective control (stable rule, NOT api-order dependent).
    """

    def __init__(self, permissions: dict[str, list[str]] | None = None,
                 min_setpoint_C: float = 10.0,
                 max_setpoint_C: float = 30.0) -> None:
        self.permissions = permissions or {}
        self.min_setpoint_C = min_setpoint_C
        self.max_setpoint_C = max_setpoint_C
        self._seen: set[str] = set()

    def resolve(self, decisions: DecisionBatch, snapshot: Any = None,
                capabilities: Any = None, active_controls: Any = None
                ) -> tuple[ValidatedControls, list[ActionOutcome]]:
        ordered = sorted(decisions.decisions, key=lambda d: d.request_id)
        outcomes: list[ActionOutcome] = []
        winners: dict[str, tuple[str, HouseholdControl]] = {}
        for d in ordered:
            if d.request_id in self._seen:
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.DUPLICATE,
                    reason_code="request_id_already_resolved",
                    requested_action=d, resolver_version=RESOLVER_VERSION))
                continue
            # persons absent from the table may only HOLD (deny-by-default)
            allowed = (d.action_type == ActionType.HOLD
                       or d.action_type.value in self.permissions.get(
                           d.person_id, []))
            if not allowed:
                self._seen.add(d.request_id)
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.REJECTED,
                    reason_code="no_permission", requested_action=d,
                    resolver_version=RESOLVER_VERSION,
                    permission_rule="fixture_permission_table"))
                continue
            self._seen.add(d.request_id)
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT:
                val = d.requested_value or 0.0
                clipped = min(self.max_setpoint_C, max(self.min_setpoint_C, val))
                status = (OutcomeStatus.CLIPPED if clipped != val
                          else OutcomeStatus.ACCEPTED)
                ctrl = HouseholdControl(
                    household_id=d.household_id, room_target_C=clipped,
                    source_request_ids=[d.request_id])
                prev = winners.get(d.household_id)
                if prev is None or d.request_id > prev[0]:
                    winners[d.household_id] = (d.request_id, ctrl)
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=status,
                    reason_code="authorized_local_target",
                    requested_action=d,
                    validated_action=ValidatedAction(
                        action_type=d.action_type, value=clipped,
                        unit=d.unit,
                        clipped_from=val if clipped != val else None),
                    applied_action=AppliedAction(
                        household_id=d.household_id, room_target_C=clipped,
                        effective_from_s=d.effective_from_s,
                        valid_until_s=d.valid_until_s),
                    resolver_version=RESOLVER_VERSION,
                    permission_rule="fixture_permission_table",
                    conflict_rule_version="max_request_id_v1"))
            else:
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.ACCEPTED,
                    reason_code="recorded", requested_action=d,
                    resolver_version=RESOLVER_VERSION))
        controls = ValidatedControls(
            schema_version=CONTRACT_VERSION, run_id=decisions.run_id,
            tick_id=decisions.tick_id, elapsed_s=decisions.elapsed_s,
            snapshot_id=decisions.snapshot_id,
            household_controls=[c for _, c in winners.values()],
            outcomes=outcomes)
        return controls, outcomes


@dataclass
class FixtureHouseholdState:
    spec: ScenarioHousehold
    T_air_C: float
    target_C: float
    cumulative_thermal_kWh: float = 0.0


class FixtureThermalBackend:
    """Analytic 1R1C + ideal room tracking with capacity cap (fixture only)."""

    def __init__(self, households: list[ScenarioHousehold],
                 gains_per_person_W: float = 90.0,
                 appliance_gain_fraction: float = 0.9) -> None:
        self.states: dict[str, FixtureHouseholdState] = {
            h.household_id: FixtureHouseholdState(
                spec=h, T_air_C=h.initial_temperature_C,
                target_C=(h.initial_target_C
                          if h.initial_target_C is not None else 20.0))
            for h in households}
        self.gains_per_person_W = gains_per_person_W
        self.appliance_gain_fraction = appliance_gain_fraction

    def reset(self, parameters: Any = None, initial_state: Any = None) -> None:
        for st in self.states.values():
            st.T_air_C = st.spec.initial_temperature_C
            st.target_C = (st.spec.initial_target_C
                           if st.spec.initial_target_C is not None else 20.0)
            st.cumulative_thermal_kWh = 0.0

    def step(self, state: Any, dt_s: int, weather: Any,
             behavior: BehaviorFrame,
             validated_controls: ValidatedControls | None) -> StepResult:
        T_out = getattr(weather, "outdoor_temperature_C", None)
        if T_out is None and isinstance(weather, dict):
            T_out = weather.get("outdoor_temperature_C")
        T_out = 0.0 if T_out is None else float(T_out)
        solar = getattr(weather, "solar_gain_W", None) or (
            weather.get("solar_gain_W") if isinstance(weather, dict) else 0.0)
        solar = float(solar or 0.0)
        ctrl_target = {c.household_id: c.room_target_C
                       for c in (validated_controls.household_controls
                                 if validated_controls else [])
                       if c.room_target_C is not None}
        beh = {h.household_id: h for h in behavior.households}
        results: list[HouseholdStepResult] = []
        next_hh: dict[str, HouseholdNextState] = {}
        for hid, st in self.states.items():
            spec = st.spec
            if hid in ctrl_target:
                st.target_C = ctrl_target[hid]
            bh = beh.get(hid)
            present = (bh.occupants_present if bh and
                       bh.occupants_present is not None
                       else (1 if bh and bh.household_occupied else 0))
            non_hvac = (bh.non_hvac_electric_power_W
                        if bh and bh.non_hvac_electric_power_W is not None
                        else 0.0)
            gains = (solar + non_hvac * self.appliance_gain_fraction
                     + present * self.gains_per_person_W)
            cap = spec.heating_capacity_W or 0.0
            a = spec.UA_W_K / spec.C_J_K
            T_start = st.T_air_C
            tgt = st.target_C
            if a > 0:
                decay = math.exp(-a * dt_s)
                T_inf_req = (tgt - T_start * decay) / (1.0 - decay)
                heat_req = (T_inf_req * spec.UA_W_K
                            - spec.UA_W_K * T_out - gains)
            else:
                heat_req = ((tgt - T_start) * spec.C_J_K / dt_s
                            - gains - spec.UA_W_K * (T_out - T_start))
            heat = max(0.0, min(heat_req, cap))
            T_end = _analytic_step(T_start, T_out, gains, heat,
                                   spec.UA_W_K, spec.C_J_K, dt_s)
            kwh = heat * dt_s / 3_600_000.0
            st.cumulative_thermal_kWh += kwh
            st.T_air_C = T_end
            cop = spec.cop or 1.0
            results.append(HouseholdStepResult(
                household_id=hid,
                temperature_start_C=T_start, temperature_end_C=T_end,
                heating_delivered_W_avg=heat, cooling_removed_W_avg=0.0,
                internal_and_solar_gain_W_avg=gains,
                envelope_heat_W_avg=spec.UA_W_K * (T_out - (T_start + T_end) / 2),
                thermal_delivered_kWh=kwh,
                hvac_final_energy_kWh=CarrierEnergy(electricity=kwh / cop),
                non_hvac_electricity_kWh=non_hvac * dt_s / 3_600_000.0,
                storage_change_J=spec.C_J_K * (T_end - T_start),
                energy_balance_residual_J=None,
                capacity_limited=heat >= cap and T_end < tgt - 1e-9,
                unmet_target_K_end=max(0.0, tgt - T_end)))
            next_hh[hid] = HouseholdNextState(
                T_air_C=T_end, T_mass_C=None,
                equipment_mode=EquipmentMode.IDEAL_ROOM_TRACKING,
                terminal_latch=None, room_target_C=tgt)
        return StepResult(
            schema_version=CONTRACT_VERSION, run_id=behavior.run_id,
            tick_id=behavior.tick_id, elapsed_s=behavior.elapsed_s,
            dt_s=dt_s, interval_end_s=behavior.elapsed_s + dt_s,
            households=results,
            action_outcomes=(validated_controls.outcomes
                             if validated_controls else []),
            next_state=NextState(
                elapsed_s=behavior.elapsed_s + dt_s, households=next_hh,
                buildings={}, cumulative_thermal_delivered_kWh=sum(
                    s.cumulative_thermal_kWh for s in self.states.values())),
            fixture_calculation=FIXTURE_PHYSICS_NOTE)

    def snapshot(self) -> dict:
        return {hid: {"T_air_C": s.T_air_C, "target_C": s.target_C,
                      "cumulative_thermal_kWh": s.cumulative_thermal_kWh}
                for hid, s in self.states.items()}

    def restore(self, state: dict) -> None:
        for hid, s in state.items():
            self.states[hid].T_air_C = s["T_air_C"]
            self.states[hid].target_C = s["target_C"]
            self.states[hid].cumulative_thermal_kWh = \
                s["cumulative_thermal_kWh"]
