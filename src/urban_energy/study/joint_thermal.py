"""Run the paired joint-pilot thermal branches through the closed loop."""
from __future__ import annotations

import argparse
import asyncio
import csv
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import zip_longest
from math import isclose
import json
from pathlib import Path
import re

import numpy as np
import yaml

from ..behavior.survey_feedback.policy import SurveyFeedbackPolicy
from ..comfort.evaluator import _band_times
from ..contracts import BehaviorFrame, HouseholdBehavior, OccupancySemantics, SourceKind
from ..contracts.base import CONTRACT_VERSION
from ..contracts.enums import ActionType, EquipmentMode
from ..contracts.scenario import ScenarioConfig
from ..parameters.thermal.mapping import params_from_scenario
from ..parameters.thermal.models import BuildingThermalParams
from ..simulation.runner import policy_profiles, run_closed_loop


WARMUP_S = 14 * 86400
EVENT_START_S = WARMUP_S + 17 * 3600
EVENT_END_S = WARMUP_S + 22 * 3600
HORIZON_S = EVENT_END_S + 72 * 3600
REPLAY_STEP_S = 900
HOUSEHOLDS = frozenset("23 248 251 284 361 389 407 446 668 684 691 721 747 753 788 917".split())
DEFAULT_CONFIG = Path("outputs/postal_matching_2026-11-25/formal_prepare_final/ordinary/configs/"
                      "accepted19_pilot21-ideal_room_tracking-r000-with_dr.yaml")


@dataclass(frozen=True)
class Candidate:
    variant_id: str
    thermal_option_id: str
    target_K: float = 0.0


class ReplaySource:
    """Separate private metered watts from sensible watts inside the dwelling."""

    def __init__(self, replay: dict[str, np.ndarray], choices: dict[str, Candidate]):
        self.replay = replay
        self.choices = choices
        self.run_id = ""
        self.buildings = {}

    def reset(self, run_config, entity_map=None):
        self.run_id = run_config.run_id
        self.buildings = {h.household_id: h.building_id for h in run_config.households}

    async def frame(self, elapsed_s, dt_s):
        idx, offset = divmod(elapsed_s, REPLAY_STEP_S)
        if offset + dt_s > REPLAY_STEP_S:
            raise ValueError("closed-loop interval crossed an appliance replay boundary")
        rows = []
        for hid, choice in self.choices.items():
            meter_w, gain_w, occupancy, sleeping = self.replay[choice.variant_id][idx]
            occupied = bool(occupancy)
            rows.append(HouseholdBehavior(
                household_id=hid, building_id=self.buildings[hid],
                household_occupied=occupied, household_sleeping=bool(sleeping),
                occupancy_semantics=OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN,
                activity_code="sleep_home" if sleeping else "leisure_home" if occupied else "away",
                non_hvac_electric_power_W=float(meter_w),
                non_hvac_sensible_gain_W=float(gain_w), authoritative_power="aggregate",
                mapping_provenance="joint pilot private appliance replay",
            ))
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self.run_id, tick_id=elapsed_s // REPLAY_STEP_S,
            elapsed_s=elapsed_s, dt_s=dt_s, source_kind=SourceKind.ARCHIVED_TRACE,
            source_run_id="joint_pilot_daily_appliance_replay", households=rows,
        )

    def snapshot(self):
        return {"run_id": self.run_id, "source": "joint_pilot_daily_appliance_replay"}

    def restore(self, state):
        if state != self.snapshot():
            raise ValueError("checkpoint belongs to a different thermal replay")


class ConditionalConsentPolicy(SurveyFeedbackPolicy):
    """Only the first invitation response changes for an explicitly consented amount."""

    def __init__(self, params, consented_K):
        super().__init__(params)
        self.consented_K = consented_K

    def _draw_dr_decision(self, state, prop, event_id, period):
        super()._draw_dr_decision(state, prop, event_id, period)
        amount = self.consented_K.get(state.person_id)
        if amount is not None:
            if amount <= 0 or amount > min(2, state.dr.delta_K):
                raise ValueError(f"conditional option exceeds frozen tolerance for {state.person_id}")
            state.dr.accepted = True
            state.dr.delta_K = amount


def as_flag(v):
    if v.lower() not in {"true", "false", "1", "0"}:
        raise ValueError(f"invalid boolean in replay table: {v!r}")
    return v.lower() in {"true", "1"}


def read_replay(inputs, anchor):
    fields = ["private_meter_w", "private_gain_w", "occupancy", "sleeping"]
    with np.load(inputs / "appliance_profiles.npz", allow_pickle=False) as data:
        positions = [data["channels"].tolist().index(name) for name in fields]
        values = data["values"][:, :, positions]
        names = data["variant_id"].tolist()
        stamps = [datetime.fromisoformat(s) for s in data["timestamps"].tolist()]
    expected = [anchor + timedelta(seconds=t) for t in range(0, HORIZON_S, REPLAY_STEP_S)]
    if [s.replace(tzinfo=None) for s in stamps] != expected:
        raise ValueError("appliance replay must cover each local quarter-hour from Jan 1 through Jan 18 22:00")
    if values.shape != (len(names), len(expected), len(fields)) or len(set(names)) != len(names):
        raise ValueError("appliance replay variant dimensions differ from index")
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError("appliance replay includes invalid negative or non-finite values")
    if not np.isin(values[:, :, 2:], [0, 1]).all() or (values[:, :, 3] > values[:, :, 2]).any():
        raise ValueError("appliance replay has inconsistent household presence")
    replay = dict(zip(names, values, strict=True))
    with (inputs / "appliance_options.csv").open(newline="") as f:
        options = list(csv.DictReader(f))
    if ({row["household_id"] for row in options} != HOUSEHOLDS
            or set(replay) != {row["variant_id"] for row in options}):
        raise ValueError("appliance options differ from replay archive")
    by_household = {}
    baseline = {}
    for hid in sorted(HOUSEHOLDS, key=int):
        rows = [r for r in options if r["household_id"] == hid]
        base, = [r["variant_id"] for r in rows if as_flag(r["is_baseline"])]
        variants = tuple(dict.fromkeys(r["variant_id"] for r in rows))
        baseline[hid] = Candidate(base, "none")
        by_household[hid] = variants
        for vid in variants:
            if not np.array_equal(replay[vid][:, 2:], replay[base][:, 2:]):
                raise ValueError(f"appliance choice changes occupancy evidence for {hid}")
            if not np.array_equal(replay[vid][:WARMUP_S // REPLAY_STEP_S], replay[base][:WARMUP_S // REPLAY_STEP_S]):
                raise ValueError(f"appliance choice changes common warm-up inputs for {hid}")
    return replay, baseline, by_household


def survey_rows(root):
    survey_path = root / "data/local/raw/households/data_survey_for_llm.csv"
    survey_hash = sha256(survey_path.read_bytes()).hexdigest()
    with (root / "data/local/derived/entity_crosswalk.csv").open(newline="") as f:
        index = {r["household_id"]: int(r["source_row_index"]) for r in csv.DictReader(f)
                 if (r["verification_status"] == "verified" and r["household_id"] in HOUSEHOLDS
                     and r["source_hash"] == survey_hash)}
    if index.keys() != HOUSEHOLDS:
        raise ValueError("thermal pilot household crosswalk is incomplete")
    with survey_path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    return {hid: rows[i] for hid, i in index.items()}


def make_metadata(scenario, wiring, survey, event):
    pids = {p.household_id: p.person_id for p in scenario.persons}
    policy_cfg = wiring["policy"]
    probe = SurveyFeedbackPolicy(policy_cfg["params"])
    profile_list = policy_profiles(wiring, scenario)
    probe.reset(profile_list, wiring.get("seed_spec") or scenario.seed_spec)
    profiles = {p["household_id"]: p for p in profile_list}
    building_models = {bid: BuildingThermalParams.model_validate(raw)
                       for bid, raw in wiring.get("buildings", {}).items()}
    if any(b.shared_heating_enabled or b.wcc_offset_allowed for b in building_models.values()):
        raise ValueError("cannot batch independent dwelling choices with shared capacity or source control")
    overrides = wiring["household_overrides"]
    params = params_from_scenario(scenario, household_overrides=overrides, buildings=building_models)
    caps = params.capabilities()
    required = {ActionType.REQUEST_LOCAL_SETPOINT, ActionType.ACCEPT_DR,
                ActionType.DECLINE_DR, ActionType.WITHDRAW_DR}
    result = {}
    for hid, pid in pids.items():
        raw = survey[hid]
        eq = overrides[hid]["equipment"]
        sources = [x["carrier"] for x in overrides[hid]["carriers"] if x["share"] > 0]
        electric = eq["final_energy_available"] and sources == ["electricity"]
        permissions = set(scenario.permissions.get(pid, ()))
        context = raw["Heating_control"]
        control = raw["heating_system_set_point_control"]
        local = (
            required <= permissions
            and ActionType.REQUEST_LOCAL_SETPOINT in caps.household_actions[hid]
            and (
                (context == "Individual" and control in {
                    "Complete control", "Partial control", "Allow HEMS to control the operation"})
                or (context == "Collective" and control == "Complete control")
            )
        )
        raw_tolerance = raw["temperature_range_set_point_change"]
        raw_bound_match = re.match(r"^([0-9]+)(?:-([0-9]+))?[^0-9]", raw_tolerance)
        raw_bound = float(raw_bound_match.group(2) or raw_bound_match.group(1)) if raw_bound_match else 0.0
        state = probe._states[pid]
        probe._draw_dr_decision(state, probe._prop[pid], event["event_id"], "evening")
        frozen = state.dr.delta_K
        voluntary = bool(electric and local)
        consent_cap = min(2.0, raw_bound, frozen) if voluntary else 0.0
        reason = "local_consent_conditioned"
        if not eq["final_energy_available"]:
            reason = "thermal_only_unresolved_carrier"
        elif not electric:
            reason = "outside_electric_hvac_service"
        elif not local:
            reason = "local_control_not_supported_or_survey_authority_unresolved"
        elif raw_bound <= 0:
            reason = "no_affirmative_raw_positive_tolerance"
        elif frozen <= 0:
            reason = "frozen_event_tolerance_zero"
        result[hid] = dict(
            household_id=hid, person_id=pid, household_members=raw["Total_number_members"],
            technology=eq["technology"], heat_source=eq["declared_carrier"],
            hvac_electric_known=eq["final_energy_available"], local_device_eligible=local,
            voluntary_invitation_eligible=voluntary, target_eligibility_reason=reason,
            survey_heating_control=context, survey_setpoint_control=control,
            raw_survey_tolerance=raw_tolerance, frozen_tolerance_class=profiles[hid]["dr_delta_class"],
            frozen_event_tolerance_K=frozen, consent_cap_K=consent_cap,
            heating_capacity_W=params.households[hid].heating_capacity_W,
            carrier_conversion=json.dumps(overrides[hid]["carriers"], sort_keys=True),
        )
    return result


def read_json_lines(path):
    with path.open() as f:
        for line in f:
            yield json.loads(line)


def write_csv(path, records):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def extract_case(run_dir, branch_index, choices, scenario, replay, metadata, anchor):
    trace = run_dir / "trace"
    case = {hid: {"event": {}, "recovery": {}} for hid in choices}
    hourly = {hid: {} for hid in choices}
    dispatch = {hid: [] for hid in choices}
    for tick in read_json_lines(trace / "dr_sessions.jsonl") if (trace / "dr_sessions.jsonl").exists() else ():
        for item in tick["participations"].values():
            hid = item["household_id"]
            if hid in choices:
                dispatch[hid].append({"elapsed_s": tick["elapsed_s"], **item})
    people = {p.household_id: p for p in scenario.persons}
    controls_by_tick = {
        hid: {r["elapsed_s"]: r for r in records}
        for hid, records in dispatch.items()
    }
    controlled_seconds = dict.fromkeys(choices, 0)
    next_second = EVENT_START_S
    for step in read_json_lines(trace / "step_results.jsonl"):
        t, dt = step["elapsed_s"], step["dt_s"]
        if t < EVENT_START_S:
            continue
        if t != next_second or t // 3600 != (t + dt - 1) // 3600:
            raise ValueError(f"thermal branch {branch_index} has a gap or crossed an hour boundary at {t}s")
        next_second = t + dt
        phase = "event" if t < EVENT_END_S else "recovery"
        hour = anchor + timedelta(seconds=(t // 3600) * 3600)
        for row in step["households"]:
            hid = row["household_id"]
            if hid not in choices:
                continue
            c = choices[hid]
            temp_start, temp_end = row["temperature_start_C"], row["temperature_end_C"]
            room_target = step["next_state"]["households"][hid]["room_target_C"]
            e_th = row["thermal_delivered_kWh"]
            electric_known = metadata[hid]["hvac_electric_known"]
            e_e = row["hvac_final_energy_kWh"]["electricity"] if electric_known else None
            meter_w, gain_w, occupied, _ = replay[c.variant_id][t // REPLAY_STEP_S]
            meter_kwh = meter_w * dt / 3_600_000
            gain_kwh = gain_w * dt / 3_600_000
            if not isclose(row["non_hvac_electricity_kWh"], meter_kwh, abs_tol=1e-12):
                raise ValueError(f"thermal meter differs from appliance replay for {hid} at {t}s")
            if not isclose(row["internal_and_solar_gain_W_avg"], gain_w + 90.0 * occupied, abs_tol=1e-8):
                raise ValueError(f"thermal sensible gains differ from ordinary appliance and occupancy replay for {hid} at {t}s")
            person = people[hid]
            _, cold_s, hot_s, cold, hot = _band_times(
                temp_start, temp_end, person.comfort_low_C, person.comfort_high_C, dt
            ) if occupied else (0.0,) * 5
            period = case[hid][phase]
            control = controls_by_tick[hid].get(t, {})
            if (phase == "event" and control.get("owns_room_target")
                    and (control.get("confirmed_delta_K") or 0) > 0):
                controlled_seconds[hid] += dt
            for field, value in (("hvac_kwh_th", e_th), ("private_appliance_meter_kwh", meter_kwh),
                                 ("private_appliance_sensible_kwh", gain_kwh),
                                 ("occupied_cold_kh", cold / 3600),
                                 ("occupied_hot_kh", hot / 3600), ("occupied_h", dt / 3600 if occupied else 0),
                                 ("capacity_limited_h", dt / 3600 if row["capacity_limited"] else 0)):
                period[field] = period.get(field, 0.0) + value
            period["hvac_kwh_e"] = period.get("hvac_kwh_e", 0.0) + e_e if electric_known else None
            period["min_actual_target_C"] = min(period.get("min_actual_target_C", room_target), room_target)
            period["max_actual_target_C"] = max(period.get("max_actual_target_C", room_target), room_target)
            for side, seconds, trailing in (("cold", cold_s, temp_end < person.comfort_low_C),
                                            ("hot", hot_s, temp_end > person.comfort_high_C)):
                max_field, streak_field = f"max_continuous_{side}_h", f"_{side}_streak_h"
                streak = period.get(streak_field, 0.0) + seconds / 3600 if seconds > 0 else 0.0
                period[max_field] = max(period.get(max_field, 0.0), streak)
                period[streak_field] = streak if trailing else 0.0
            if hour not in hourly[hid]:
                hourly[hid][hour] = dict(hvac_kwh_th=0.0, hvac_kwh_e=0.0 if electric_known else None)
            h = hourly[hid][hour]
            h["hvac_kwh_th"] += e_th
            if electric_known:
                h["hvac_kwh_e"] += e_e

    if next_second != HORIZON_S:
        raise ValueError(f"thermal branch {branch_index} ended at {next_second}s")
    option_rows, hour_rows = [], []
    for hid, c in choices.items():
        key = dict(household_id=hid, variant_id=c.variant_id, thermal_option_id=c.thermal_option_id)
        periods = {f"{phase}_{name}": value for phase, metrics in case[hid].items()
                   for name, value in metrics.items() if not name.startswith("_")}
        logs = dispatch[hid]
        final = logs[-1] if logs else {}
        states = list(dict.fromkeys(x["status"] for x in logs))
        option_rows.append({**key, "branch_index": branch_index, "eligible": True, "option_target_K": c.target_K,
                            "heat_source": metadata[hid]["heat_source"],
                            "technology": metadata[hid]["technology"],
                            "household_members": metadata[hid]["household_members"],
                            "positive_thermal_dr_applied": controlled_seconds[hid] > 0,
                            "event_controlled_h": controlled_seconds[hid] / 3600,
                            "accepted": "accepted" in states,
                            "withdrawn": "withdrawn" in states,
                            "dr_status": final.get("status", "not_offered"),
                            "dr_status_history": "|".join(states),
                            "confirmed_delta_K": final.get("confirmed_delta_K"),
                            "confirmed_target_C": final.get("confirmed_target_C"),
                            "control_state": final.get("control_state"),
                            "restore_state": final.get("restore_state"),
                            **periods})
        if len(hourly[hid]) != 77:
            raise ValueError(f"incomplete thermal replay for {hid}: {len(hourly[hid])} hours")
        hour_rows.extend({**key, "timestamp": hour.isoformat(), **row} for hour, row in hourly[hid].items())
    return option_rows, hour_rows


async def run(args):
    config = args.config or args.project_root / DEFAULT_CONFIG
    accepted = yaml.safe_load(config.read_text())
    scenario = ScenarioConfig.model_validate(accepted["scenario"])
    wiring = accepted["closed_loop"]
    scenario = scenario.model_copy(update={
        "horizon_s": HORIZON_S,
        "households": [h for h in scenario.households if h.household_id in HOUSEHOLDS],
        "persons": [p for p in scenario.persons if p.household_id in HOUSEHOLDS],
    })
    if (scenario.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING
            or len(scenario.households) != len(HOUSEHOLDS)
            or len(scenario.persons) != len(HOUSEHOLDS)
            or (scenario.decision_check_s, scenario.physics_substep_s) != (300, 60)
            or wiring.get("extra_ventilation")
            or wiring.get("events")):
        raise ValueError("thermal configuration does not match the single-event ordinary ideal reference")
    event = {**wiring["dr_events"][0]}
    if (event["start_s"], event["end_s"], event["offered_delta_K"]) != (EVENT_START_S, EVENT_END_S, 2.0):
        raise ValueError("accepted reference event does not match Jan 15 17:00-22:00")
    anchor = datetime.fromisoformat(scenario.calendar_start).replace(tzinfo=None)
    inputs = args.pilot_root / "inputs"
    bound_paths = [config, inputs / "appliance_profiles.npz", inputs / "appliance_options.csv"]
    hashes = {p: sha256(p.read_bytes()).hexdigest() for p in bound_paths}
    replay, baseline, variants = read_replay(inputs, anchor)
    wiring["source"] = {"kind": "joint_pilot_daily_appliance_replay"}
    metadata = make_metadata(scenario, wiring, survey_rows(args.project_root), event)
    out = args.pilot_root / "thermal"
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"choose a fresh thermal output directory instead of {out}")
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "thermal_households.csv", list(metadata.values()))

    all_candidates = {}
    for hid, vids in variants.items():
        targets = [Candidate(vid, f"target_{d:g}", d) for vid in vids for d in (0.5, 1, 2)
                   if d <= metadata[hid]["consent_cap_K"]]
        all_candidates[hid] = [Candidate(vid, key) for vid in vids for key in ("none", "voluntary")] + targets
    kwargs = dict(scenario=scenario, config_dir=config.parent, repo_root=args.project_root,
                  checkpoint_interval_ticks=10_000)
    common = out / "runs" / "warmup"
    warm_scenario = scenario.model_copy(update={"decision_check_s": REPLAY_STEP_S})
    status = await run_closed_loop(
        **{**kwargs, "scenario": warm_scenario},
        wiring={**wiring, "dr_events": []}, run_dir=common,
        max_ticks=WARMUP_S // REPLAY_STEP_S, trace_names=set(),
        behavior_source=ReplaySource(replay, baseline),
    )
    if status["completed_s"] != WARMUP_S or status["first_failure"] or status["energy_balance_violations"]:
        raise ValueError(f"thermal warm-up failed: {status}")
    checkpoint = json.loads((common / "checkpoint.json").read_text())
    if checkpoint["elapsed_s"] != WARMUP_S or checkpoint["last_completed_delta_s"] != REPLAY_STEP_S:
        raise ValueError("thermal checkpoint does not end at the planned 14-day boundary")
    print(f"warm-up complete to {WARMUP_S}s on the {REPLAY_STEP_S}s grid", flush=True)
    pre_event_ticks = EVENT_START_S // REPLAY_STEP_S
    common_conditioning = all(
        np.array_equal(replay[vid][:pre_event_ticks], replay[baseline[hid].variant_id][:pre_event_ticks])
        for hid, vids in variants.items() for vid in vids
    )
    if common_conditioning:
        conditioning = out / "runs" / "event_start"
        status = await run_closed_loop(
            **kwargs, wiring={**wiring, "dr_events": []}, run_dir=conditioning,
            max_ticks=(EVENT_START_S - WARMUP_S) // scenario.decision_check_s,
            resume_state=deepcopy(checkpoint), trace_names=set(), behavior_source=ReplaySource(replay, baseline),
        )
        if status["completed_s"] != EVENT_START_S or status["first_failure"] or status["energy_balance_violations"]:
            raise ValueError(f"pre-event thermal conditioning failed: {status}")
        checkpoint = json.loads((conditioning / "checkpoint.json").read_text())
        print(f"identical replay through event start; fork at {checkpoint['elapsed_s']}s", flush=True)

    arm_rows, hourly_rows = [], []
    for index, group in enumerate(zip_longest(*(all_candidates[hid] for hid in variants))):
        selected = {h: c for h, c in zip(variants, group, strict=True) if c is not None}
        branch = {**baseline, **selected}
        offers, consented = [], {}
        for hid, c in selected.items():
            meta = metadata[hid]
            pid = meta["person_id"]
            if c.thermal_option_id == "voluntary" and meta["voluntary_invitation_eligible"]:
                offers.append({**event, "person_id": pid})
            elif c.target_K:
                offers.append({**event, "person_id": pid, "offered_delta_K": c.target_K})
                consented[pid] = c.target_K
        run_dir = out / "runs" / f"branch_{index:03d}"
        status = await run_closed_loop(
            **kwargs, wiring={**wiring, "dr_events": offers}, run_dir=run_dir,
            resume_state=deepcopy(checkpoint), trace_names={"step_results", "dr_sessions", "actions", "validated_controls"},
            behavior_source=ReplaySource(replay, branch),
            policy=ConditionalConsentPolicy(wiring["policy"]["params"], consented),
        )
        if status["status"] != "completed" or status["energy_balance_violations"]:
            raise ValueError(f"thermal branch failed: {status}")
        o, h = extract_case(run_dir, index, selected, scenario, replay, metadata, anchor)
        arm_rows.extend(o)
        hourly_rows.extend(h)
        print(f"completed branch {index:03d} with {len(selected)} choices", flush=True)
    if any(sha256(p.read_bytes()).hexdigest() != h for p, h in hashes.items()):
        raise ValueError("thermal reference or appliance replay changed while the pilot was running")

    by_key = {(r["household_id"], r["variant_id"], r["thermal_option_id"]): r for r in arm_rows}
    same_unoffered = 0
    kpis = [k for k in arm_rows[0] if k.startswith(("event_", "recovery_"))]
    for row in arm_rows:
        hid = row["household_id"]
        if row["thermal_option_id"] == "voluntary" and not metadata[hid]["voluntary_invitation_eligible"]:
            paired = by_key[hid, row["variant_id"], "none"]
            if any(paired[k] != row[k] for k in kpis) or row["dr_status"] != "not_offered":
                raise ValueError(f"thermal batch changed an unoffered household {hid}")
            same_unoffered += 1
    write_csv(out / "thermal_options.csv", arm_rows)
    write_csv(out / "thermal_hourly.csv", hourly_rows)
    manifest = dict(
        accepted_config=str(config), config_sha256=hashes[config],
        run_engine="run_closed_loop / DRSessionManager / CPU ThermalBackend",
        equipment_mode=scenario.equipment_mode.value, calendar_start=scenario.calendar_start,
        source_interval_s=REPLAY_STEP_S, decision_interval_s=scenario.decision_check_s,
        physics_substep_s=scenario.physics_substep_s, common_warmup_s=WARMUP_S,
        warmup_decision_interval_s=REPLAY_STEP_S, paired_branch_start_s=checkpoint["elapsed_s"],
        event_start_s=EVENT_START_S, event_end_s=EVENT_END_S, horizon_s=HORIZON_S,
        absolute_exposure="household home/sleep replay applied to one representative resident with fixed accepted comfort band",
        target_consent="conditional assumed explicit consent within both raw and frozen tolerance; standard feedback and withdrawal remain active",
        simulated_scope="private appliance sensible gains + people + ordinary envelope; heating electric from declared energy conversion; no PV",
        modeling_basis="capacity-limited technology-neutral room control, COP mapping retained; shared source control excluded",
        ideal_solver="analytic interval update under piecewise-constant weather and gains; 60-second reference setting governs dynamic equipment modes",
        shared_initial_checkpoint_sha256=sha256(
            (out / "runs" / ("event_start" if common_conditioning else "warmup") / "checkpoint.json").read_bytes()
        ).hexdigest(),
        appliance_archive_sha256=hashes[inputs / "appliance_profiles.npz"],
        appliance_options_sha256=hashes[inputs / "appliance_options.csv"],
        identical_unoffered_batch_comparisons=same_unoffered,
        cases=len(arm_rows), hourly_rows=len(hourly_rows),
    )
    (out / "thermal_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--pilot-root", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
