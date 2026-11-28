"""Run paired residential solar/evening service arms through the shared closed loop."""
from __future__ import annotations

import argparse
import asyncio
import csv
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from hashlib import sha256
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

import numpy as np
import yaml

from urban_energy.behavior.survey_feedback.policy import SurveyFeedbackPolicy
from urban_energy.comfort.evaluator import _band_times
from urban_energy.contracts.scenario import ScenarioConfig
from urban_energy.parameters.thermal.mapping import params_from_scenario
from urban_energy.parameters.thermal.models import BuildingThermalParams
from urban_energy.simulation import runner as shared_runner
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.controls.equipment.ideal import ideal_heating_demand_W
from urban_energy.simulation.weather import make_weather_provider
from urban_energy.study.joint_thermal import (
    Candidate, DEFAULT_CONFIG, HOUSEHOLDS, ReplaySource, make_metadata, survey_rows,
)
from urban_energy.thermal.carriers import final_energy_kWh
from urban_energy.thermal.rc import step_1r1c


SLOT = 900
STEP = 300
DAY = 96
PRE = 14 * DAY
END = 21 * DAY
HORIZON = 24 * DAY
CHANNELS = (
    "private_meter_kwh", "outside_meter_kwh", "private_sensible_kwh",
    "outside_sensible_kwh", "hvac_kwh_th", "hvac_kwh_e",
    "temperature_start_c", "temperature_end_c", "room_target_c", "occupied_h",
    "occupied_cold_kh", "occupied_hot_kh", "capacity_limited_h", "thermal_dr_controlled_h",
)
COMFORT_CHANNELS = (
    "temperature_start_c", "temperature_end_c", "occupied_h", "occupied_cold_kh",
    "occupied_hot_kh", "cold_h", "hot_h", "room_target_c", "hvac_kwh_e",
)
ARMS = ("baseline", "evening_voluntary", "solar_voluntary", "joint_voluntary",
        "evening_target", "solar_target", "joint_target")
EVENING = slice(68, 88)


class EventConsentPolicy(SurveyFeedbackPolicy):
    """Condition initial positive consent only for an explicitly selected offer."""

    def __init__(self, params, consented):
        super().__init__(params)
        self.consented = consented

    def _draw_dr_decision(self, state, prop, event_id, period):
        super()._draw_dr_decision(state, prop, event_id, period)
        cap = self.consented.get((state.person_id, event_id))
        if cap is not None:
            if not 0 < cap <= min(2, state.dr.delta_K) + 1e-12:
                raise ValueError("Conditional offer exceeds the frozen event tolerance.")
            state.dr.accepted = True
            state.dr.delta_K = cap


class CompactTrace:
    def __init__(self, hids, scenario, start, stop, step, replay, metadata):
        self.hids = hids
        self.start = start
        self.stop = stop
        self.step = step
        self.replay = replay
        self.meta = metadata
        self.people = {p.household_id: p for p in scenario.persons}
        self.positions = {h: i for i, h in enumerate(hids)}
        self.quarter = np.zeros((len(hids), stop - start, len(CHANNELS)))
        self.substep = np.zeros((len(hids), (stop - start) * SLOT // step, len(COMFORT_CHANNELS)))
        self.next_s = start * SLOT

    def __call__(self, result, manager):
        elapsed_s, dt_s = result.elapsed_s, result.dt_s
        if elapsed_s != self.next_s or dt_s != self.step:
            raise ValueError("Trace must follow the contiguous declared grid.")
        self.next_s += dt_s
        q = elapsed_s // SLOT - self.start
        u = (elapsed_s - self.start * SLOT) // self.step
        for row in result.households:
            hid = row.household_id
            i = self.positions[hid]
            system = self.quarter[i, q]
            t0, t1 = row.temperature_start_C, row.temperature_end_C
            target = result.next_state.households[hid].room_target_C
            _, _, gain_w, _, occupied, _ = self.replay[hid][elapsed_s // SLOT]
            if abs(row.internal_and_solar_gain_W_avg - (gain_w + 90 * occupied)) > 1e-8:
                raise ValueError(f"Private replay gain mismatch in {hid} at {elapsed_s}.")
            person = self.people[hid]
            _, cold_s, hot_s, cold, hot = _band_times(
                t0, t1, person.comfort_low_C, person.comfort_high_C, dt_s
            ) if occupied else (0,) * 5
            electricity = row.hvac_final_energy_kWh.electricity if self.meta[hid]["hvac_electric_known"] else np.nan
            controlled = hid in manager._hh_owner
            system[4] += row.thermal_delivered_kWh
            system[5] += electricity
            if elapsed_s % SLOT == 0:
                system[6] = t0
            system[7:9] = t1, target
            system[9:] += np.array([occupied * dt_s, cold, hot,
                                    bool(row.capacity_limited) * dt_s, controlled * dt_s]) / 3600
            self.substep[i, u, :] = (
                t0, t1, occupied * dt_s / 3600, cold / 3600, hot / 3600,
                cold_s / 3600, hot_s / 3600, target, electricity,
            )
            meter_w = self.replay[hid][elapsed_s // SLOT, 0]
            if abs(row.non_hvac_electricity_kWh - meter_w * dt_s / 3_600_000) > 1e-12:
                raise ValueError(f"Private replay meter mismatch in {hid} at {elapsed_s}.")

    def finish(self):
        if self.next_s != self.stop * SLOT:
            raise ValueError("Thermal run ended early.")
        for i, hid in enumerate(self.hids):
            self.quarter[i, :, :4] = self.replay[hid][self.start:self.stop, :4] / 4000
        return self.quarter, self.substep


def day_event(stamps, first):
    return dict(event_id=f"peak-{stamps[first][:10]}",
                start_s=(first + 68) * SLOT, end_s=(first + 88) * SLOT,
                offered_delta_K=2.0, direction="heating")


def expected_event_electric(hp, first, reference, load, outdoor, setback, initial_temp):
    """Forecast evening input with known EPW and nominal feedback targets frozen."""
    offset = (first - PRE) * SLOT // STEP
    start, stop = EVENING.start * SLOT // STEP, EVENING.stop * SLOT // STEP
    temp = initial_temp
    electricity = 0.0
    for i in range(stop):
        t = offset + i
        target = reference[t, 7] - (setback if i >= start else 0)
        quarter = first + i * STEP // SLOT
        r = load[quarter]
        gains = r[2] + 90 * r[4]
        demand = ideal_heating_demand_W(hp, temp, outdoor[t], gains, STEP, target)
        temp = step_1r1c(temp, outdoor[t], gains + demand.heat_W - demand.cool_W,
                       hp.ua_W_K, hp.c_J_K, STEP).t_end_C
        if i >= start:
            electricity += final_energy_kWh(hp, demand.heat_W * STEP / 3_600_000,
                                            demand.cool_W * STEP / 3_600_000, outdoor[t]).electricity
    return electricity


def target_menu(cap):
    return sorted({0., *(d for d in (.25, .5, 1., 1.5, 2.) if d <= cap), cap})


def as_source(replay):
    return ReplaySource({hid: rows[:, [0, 2, 4, 5]].copy() for hid, rows in replay.items()},
                        {hid: Candidate(hid, "none") for hid in replay})


def read_cases(directory, hids, stamps):
    from weeks_wet import WetSchedule
    with np.load(directory / "baseline.npz", allow_pickle=False) as archive:
        if archive["timestamps"].tolist() != stamps:
            raise ValueError("Baseline timestamps are misaligned.")
        by_id = archive["household_id"].tolist()
        values = {hid: archive["values"][by_id.index(hid)].copy() for hid in hids}
        wet_w = {hid: archive["wet_w"][by_id.index(hid)].copy() for hid in hids}
    with (directory / "cycles.csv").open(newline="") as handle:
        cycles = defaultdict(list)
        for row in csv.DictReader(handle):
            cycles[row["household_id"]].append(row)
    metadata = json.loads((directory / "household_metadata.json").read_text())
    return values, wet_w, cycles, metadata, WetSchedule


class PlannedSource(ReplaySource):
    """Commit task and room-control offers before the first interval of a new day."""

    def __init__(self, arm, cases, hids, stamps, pv, ref, params, events,
                 per_event_meta, outdoor, season, replicate):
        values, wet_w, cycles, wet_meta, WetSchedule = cases
        source = as_source(values)
        super().__init__(source.replay, source.choices)
        self.arm = arm
        self.hids = hids
        self.stamps = stamps
        self.quarter, self.substep = ref
        self.params = params
        self.events = events
        self.per_event_meta = per_event_meta
        self.outdoor = outdoor
        self.values = values
        self.schedules = {}
        self.offers = []
        self.consented = {}
        self.records = defaultdict(dict)
        service_days = [stamps[first][:10] for first in events]
        for hid in hids:
            raw = wet_meta[hid]
            self.schedules[hid] = WetSchedule(
                stamps, values[hid], wet_w[hid], cycles[hid], raw["fixed_laundry"],
                raw["probabilities"], raw["deadlines"], pv, (season, replicate, hid),
                solar_service_days=service_days,
            )

    async def frame(self, elapsed_s, dt_s):
        first, offset = divmod(elapsed_s, SLOT)
        if offset == 0 and first in self.events:
            for i, hid in enumerate(self.hids):
                self.plan_household(i, hid, first, self.events[first])
                self.replay[hid][first:] = self.values[hid][first:, [0, 2, 4, 5]]
        return await super().frame(elapsed_s, dt_s)

    def plan_household(self, i, hid, first, event):
        arm = self.arm
        schedule = self.schedules[hid]
        day = self.stamps[first][:10]
        eid = event["event_id"]
        meta = self.per_event_meta[eid][hid]
        available = meta["hvac_electric_known"]
        baseline_heat = np.nan_to_num(self.quarter[i, :, 5])
        window = slice(first + 68, first + 88)
        gross_ref = self.quarter[i, window, [0, 5]].sum() if available else np.nan
        quota = .1 * gross_ref if available else None
        expected = baseline_heat + schedule.values[:, 0] / 4000
        # A known electric meter is needed to infer private PV export and its use.
        if available and arm in {"solar_voluntary", "joint_voluntary"}:
            schedule.voluntary_solar(day, expected)
        elif available and arm in {"solar_target", "joint_target"}:
            schedule.conditional_solar(day, expected)
        expected = baseline_heat + schedule.values[:, 0] / 4000
        if arm in {"evening_voluntary", "joint_voluntary"}:
            schedule.voluntary_evening(day, expected)
            if meta["voluntary_invitation_eligible"]:
                self.offers.append({**event, "person_id": meta["person_id"]})
        elif available and arm in {"evening_target", "joint_target"}:
            self.choose_target(i, hid, first, event, day, meta, quota, gross_ref, schedule,
                               expected, baseline_heat, window)
        if not np.array_equal(self.values[hid][:first], schedule.values[:first]):
            raise ValueError(f"Task plan rewrote completed intervals for {hid} on {day}.")
        self.values[hid][first:] = schedule.values[first:]

    def choose_target(self, i, hid, first, event, day, meta, quota, gross_ref,
                      schedule, expected, baseline_heat, window):
        # First shift positive-support wet loads when their forecast aggregate
        # contribution, including sensible heat, helps close the daily gap.
        if first == PRE:
            initial_temp = self.substep[i, 0, 0]
        else:
            initial_temp = self.trace.quarter[i, first - PRE - 1, 7]
        hp = self.params.households[hid]

        def gross_for(load, amount):
            return load[window, 0].sum() / 4000 + expected_event_electric(
                hp, first, self.substep[i], load, self.outdoor, amount, initial_temp,
            )

        options = schedule.target_options(day, expected)
        no_heat_gross = gross_for(schedule.values, 0.)
        selected_wet = []
        while gross_ref - no_heat_gross < quota - 1e-9:
            candidates = []
            for move in options:
                if (not schedule.can_apply(move) or move.delta_kwh[window].sum() >= -1e-9):
                    continue
                proposed = schedule.values.copy()
                proposed[:, 0] += move.delta_kwh * 4000
                proposed[:, 2] += move.delta_kwh * 2000
                gross = gross_for(proposed, 0.)
                if gross < no_heat_gross - 1e-9:
                    candidates.append((gross, abs(move.delay_slots), move.gid, move))
            if not candidates:
                break
            no_heat_gross, _, _, move = min(candidates, key=lambda option: option[:3])
            schedule.apply(move, "conditional_target", expected)
            selected_wet.append(move.gid)
            expected = baseline_heat + schedule.values[:, 0] / 4000
        cap = meta["consent_cap_K"]
        forecast = [(0., gross_ref - no_heat_gross)]
        forecast.extend((amount, gross_ref - gross_for(schedule.values, amount))
                        for amount in target_menu(cap) if amount > 0)
        meets = [amount for amount, reduction in forecast if reduction >= quota - 1e-9]
        chosen = min(meets) if meets else max(forecast, key=lambda option: (option[1], -option[0]))[0]
        if chosen > 0:
            pid = meta["person_id"]
            self.offers.append({**event, "person_id": pid, "offered_delta_K": chosen})
            self.consented[pid, event["event_id"]] = chosen
        self.records[hid][day] = dict(
            quota_kwh=quota, chosen_setback_k=chosen, starting_temperature_c=initial_temp,
            heat_menu_gross_reduction_kwh=forecast, wet_target_group_ids=selected_wet,
        )

    def finalize(self):
        for hid, schedule in self.schedules.items():
            self.records[hid].update(wet_moves=schedule.ledger, wet_offers=schedule.offers)
        return self.records


async def run_case(args, season, replicate):
    root, destination = args.root, args.output
    config = root / DEFAULT_CONFIG.with_name(DEFAULT_CONFIG.name.replace("r000", replicate))
    accepted = yaml.safe_load(config.read_text())
    scenario = ScenarioConfig.model_validate(accepted["scenario"])
    wiring = accepted["closed_loop"]
    anchor = datetime(2025, 1 if season == "winter" else 4,
                      1 if season == "winter" else 2, tzinfo=ZoneInfo("Europe/Zurich"))
    stamps = [(anchor.astimezone(timezone.utc) + timedelta(seconds=k * SLOT))
              .astimezone(anchor.tzinfo).isoformat() for k in range(HORIZON)]
    scenario = scenario.model_copy(update={
        "calendar_start": stamps[0], "horizon_s": HORIZON * SLOT,
        "run_id": f"joint-weeks-{season}-{replicate}",
        "seed_spec": scenario.seed_spec.model_copy(update={"replicate_id": replicate}),
        "households": [h for h in scenario.households if h.household_id in HOUSEHOLDS],
        "persons": [p for p in scenario.persons if p.household_id in HOUSEHOLDS],
    })
    if "seed_spec" in wiring:
        wiring["seed_spec"]["replicate_id"] = replicate
    if "replicate_id" in wiring:
        wiring["replicate_id"] = replicate
    if scenario.thermal_model.value != "rc_1r1c" or wiring.get("events") or wiring.get("extra_ventilation"):
        raise ValueError("Forecast requires ordinary stand-alone 1R1C equipment.")
    wiring["source"] = {"kind": "joint_week_private_replay"}
    events = {x: day_event(stamps, x) for x in range(PRE, END, DAY)}
    survey = survey_rows(root)
    per_event_meta = {event["event_id"]: make_metadata(scenario, wiring, survey, event)
                      for event in events.values()}
    metadata = next(iter(per_event_meta.values()))
    hids = sorted(HOUSEHOLDS, key=int)
    directory = destination / "appliance" / season / replicate
    if args.benchmark:
        data = {hid: np.tile([180., 0., 100., 0., 1., 0.], (HORIZON, 1)) for hid in hids}
    else:
        case = read_cases(directory, hids, stamps)
        original, wet_w, cycles, wet_metadata, scheduler = case
        data = {hid: values.copy() for hid, values in original.items()}
    files = [config, destination / "solar" / f"{season}.csv"]
    if not args.benchmark:
        files += [directory / name for name in (
            "baseline.npz", "cycles.csv", "household_metadata.json", "manifest.json",
        )]
        files += [
            Path(__file__).resolve(), Path(__file__).with_name("weeks_wet.py").resolve(),
            Path(shared_runner.__file__).resolve(),
        ]
    input_hashes = {str(path): sha256(path.read_bytes()).hexdigest() for path in files}
    with (destination / "solar" / f"{season}.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    if [row["timestamp"] for row in rows] != stamps:
        raise ValueError("Virtual PV and thermal timestamps differ.")
    pv = np.array([float(row["pv_w"]) / 4000 for row in rows])
    builds = {bid: BuildingThermalParams.model_validate(value)
              for bid, value in wiring.get("buildings", {}).items()}
    params = params_from_scenario(scenario, household_overrides=wiring["household_overrides"],
                                  buildings=builds)
    weather = make_weather_provider(scenario, wiring, config.parent, root,
                                    household_overrides=wiring["household_overrides"],
                                    thermal_params=params, calendar_start_dt=anchor)
    outdoor = [weather.slice_at(t, STEP).outdoor_temperature_C
               for t in range(PRE * SLOT, HORIZON * SLOT, STEP)]
    target = destination / "thermal" / season / replicate
    target.mkdir(parents=True, exist_ok=True)
    common = dict(config_dir=config.parent, repo_root=root, trace_names=set(),
                  checkpoint_interval_ticks=100_000)
    with tempfile.TemporaryDirectory(dir=target) as temporary:
        work = Path(temporary)
        warm = CompactTrace(hids, scenario, 0, PRE, SLOT, data, metadata)
        warm_scenario = scenario.model_copy(update={"decision_check_s": SLOT})
        warm_dir = work / "warm"
        result = await run_closed_loop(
            **common, scenario=warm_scenario, wiring={**wiring, "dr_events": []},
            run_dir=warm_dir, max_ticks=PRE, behavior_source=as_source(data),
            step_observer=warm,
        )
        require_run(result, PRE * SLOT)
        warm_quarters, _ = warm.finish()
        checkpoint = json.loads((warm_dir / "checkpoint.json").read_text())
        print(f"{season} {replicate} common warm-up complete", flush=True)
        ref = None
        selected_arms = ("baseline",) if args.benchmark else ARMS
        for arm in selected_arms:
            if arm == "baseline":
                replay, offers, consented, source = data, [], {}, as_source(data)
            else:
                replay = {hid: values.copy() for hid, values in original.items()}
                source = PlannedSource(
                    arm, (replay, wet_w, cycles, wet_metadata, scheduler), hids, stamps,
                    pv, ref, params, events, per_event_meta, outdoor, season, replicate,
                )
                offers, consented = source.offers, source.consented
            trace = CompactTrace(hids, scenario, PRE, HORIZON, STEP, replay, metadata)
            if arm != "baseline":
                source.trace = trace
            path = work / arm
            policy = EventConsentPolicy(wiring["policy"]["params"], consented)
            status = await run_closed_loop(
                **common, scenario=scenario, wiring={**wiring, "dr_events": offers},
                run_dir=path, resume_state=deepcopy(checkpoint), policy=policy,
                behavior_source=source, step_observer=trace,
            )
            require_run(status, HORIZON * SLOT)
            quarters, behavior = trace.finish()
            combined = np.concatenate((warm_quarters, quarters), axis=1)
            if arm == "baseline":
                ref = combined, behavior
            if args.benchmark:
                break
            cp = json.loads((path / "checkpoint.json").read_text())
            records = {} if arm == "baseline" else source.finalize()
            dispatch = dict(hours={"start": 17, "end": 22}, scheduled=offers,
                            parts=cp["dr_sessions"]["parts"], decisions=records)
            tmp = path / "data.npz"
            np.savez_compressed(tmp, values=combined, channels=CHANNELS, timestamps=stamps,
                                household_id=hids, comfort5m_values=behavior,
                                comfort5m_channels=COMFORT_CHANNELS,
                                comfort5m_first_quarter=PRE, weather_outdoor_c=outdoor)
            (path / "dispatch.json").write_text(json.dumps(dispatch, allow_nan=False))
            tmp.replace(target / f"{arm}.npz")
            (path / "dispatch.json").replace(target / f"{arm}_dispatch.json")
            print(f"{season} {replicate} {arm} complete", flush=True)
    if not args.benchmark:
        (target / "households.json").write_text(json.dumps(per_event_meta, allow_nan=False))
        if any(sha256(Path(path).read_bytes()).hexdigest() != digest
               for path, digest in input_hashes.items()):
            raise ValueError("Run inputs changed during execution.")
        (target / "complete.json").write_text(json.dumps(dict(
            arms=ARMS, pre_days=14, evaluation_days=7, post_days=3, input_sha256=input_hashes,
            thermal_decision_interval_s=STEP, warmup_interval_s=SLOT,
            power_accounting="private appliance + known local HVAC electric; outside loads held separate",
        )))


def require_run(result, end):
    if (result["completed_s"] != end or result["first_failure"]
            or result["energy_balance_violations"]):
        raise ValueError(f"Closed-loop thermal run failed: {result}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--season", required=True, choices=("winter", "spring"))
    parser.add_argument("--replicate", required=True)
    parser.add_argument("--benchmark", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_case(args, args.season, args.replicate))


if __name__ == "__main__":
    main()
