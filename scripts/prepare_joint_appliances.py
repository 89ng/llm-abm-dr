"""Freeze the January appliance baseline and whole-cycle event variants."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd


START = pd.Timestamp("2025-01-01T00:00:00+01:00")
EVENT_START = START + pd.Timedelta(days=14, hours=17)
EVENT_END = START + pd.Timedelta(days=14, hours=22)
END = EVENT_END + pd.Timedelta(days=3)
STEP = pd.Timedelta(minutes=15)
TIMES = pd.date_range(START, END, freq=STEP, inclusive="left")
EVENT_FIRST, EVENT_STOP = [int((time - START) / STEP) for time in (EVENT_START, EVENT_END)]
EXCLUDED = {"345", "473", "785", "947"}
CHANNELS = ("private_meter_w", "outside_meter_w", "private_gain_w", "outside_gain_w",
            "occupancy", "sleeping")
HABITS = {"Never": 0, "Rarely": 1, "Weekly": 2, "Few times/week": 3, "Daily": 4}
BASE_SENSIBLE_FRACTION = 0.9
WET_SENSIBLE_FRACTION = 0.5
STUDY_SEED = 42
DEVICES = ("dishwasher", "washer", "dryer")


def seed_for(household_id, stream, date=""):
    key = f"{STUDY_SEED}|{household_id}|{stream}|{date}".encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "big")


def stamp(index):
    return (START + int(index) * STEP).isoformat()


def input_tables(root):
    study = root / "outputs/postal_matching_2026-11-25/formal_prepare_final/study_manifest.json"
    selection = json.loads(study.read_text())["selected_ids"]
    ids = sorted(set(selection) - EXCLUDED, key=int)
    if len(selection) != 20 or len(ids) != 16 or not EXCLUDED <= set(selection):
        raise ValueError("The corrected ordinary 20-household selection changed.")
    raw_dir = root / "data/local/raw/households"
    derived_dir = root / "data/local/derived"
    survey_path = raw_dir / "data_survey_for_llm.csv"
    household_path = raw_dir / "hvac_flexibility_household_dataset.csv"
    verification = json.loads((derived_dir / "entity_crosswalk_verify.json").read_text())
    if not verification["ok"]:
        raise ValueError("Household/survey crosswalk verification failed.")
    for key, path in [("household", household_path), ("survey", survey_path)]:
        if hashlib.sha256(path.read_bytes()).hexdigest() != verification["source_hashes"][key]:
            raise ValueError(f"Crosswalk source changed: {key}")
    crosswalk = pd.read_csv(derived_dir / "entity_crosswalk.csv", dtype=str).set_index("household_id")
    crosswalk = crosswalk.loc[ids]
    if not crosswalk["verification_status"].eq("verified").all() or not crosswalk["survey_id"].is_unique:
        raise ValueError("A selected household has no unique verified survey match.")
    survey = pd.read_csv(survey_path, dtype=str).set_index("id").loc[crosswalk["survey_id"]]
    survey.index = crosswalk.index
    households = pd.read_csv(household_path, dtype=str).set_index("household_id").loc[ids]
    return households, survey


def stock_and_habits(first, survey, counts, usage):
    result = first.copy()
    sources = {}
    for column in counts:
        value = str(survey.get(column, ""))
        if value.isdecimal():
            result[column] = int(value)
            sources[column] = "survey count"
        elif value == "More than 2":
            result[column] = 3
            sources[column] = "survey count lower bound"
        else:
            sources[column] = "fitted missing count"
    for column in usage:
        value = survey.get(column)
        if value in HABITS:
            result[column] = HABITS[value]
            sources[column] = "survey use"
        elif result.get(column.replace("_usage", "_count")) == 0:
            result[column] = 0
            sources[column] = "zero stock"
        else:
            sources[column] = "fitted missing use"
    for column in ("washer_dryer_shared", "fixed_time_use_washer_dryer"):
        if survey[column] in ("Yes", "No"):
            result[column] = survey[column]
            sources[column] = "survey"
        elif column == "fixed_time_use_washer_dryer" and result["washer_dryer_shared"] == "No":
            result[column] = "No"
            sources[column] = "private laundry; survey item skipped"
        else:
            sources[column] = "fitted missing response"
    if result["washer_dryer_shared"] == "Yes":
        for appliance in ("washer", "dryer"):
            if HABITS.get(survey[f"{appliance}_usage"], 0) > 0:
                column = f"{appliance}_count"
                if result[column] <= 0:
                    result[column] = 1
                    sources[column] = "shared service confirmed by reported use"
    for appliance in DEVICES:
        result[f"{appliance}_usage_level"] = result[f"{appliance}_usage"]
    return result, sources


def observed_response(fitted, survey):
    probabilities = fitted.copy()
    sources = {}
    response = str(survey["willingness_DR"])
    overall = next((value for prefix, value in (
        ("Very likely", 1.0), ("Somewhat likely", 0.5), ("Non likely", 0.0)
    ) if response.startswith(prefix)), None)
    sources["overall_participation"] = "fitted missing/unknown" if overall is None else "survey"
    if overall is not None:
        probabilities["overall_participation_probability"] = overall
    operation_weights = {"Always": 1.0, "Sometimes": 0.5, "Rarely": 0.0, "Never": 0.0}
    delay_limits = {"less than 1 hour": 45, "Few hours (eg 3-4 hours)": 240,
                    "By one day": 1440, "More than one day": 1440}
    durations = ("less_1h", "few_hours", "one_day")
    deadlines = {}
    for appliance in DEVICES:
        operation = survey[f"{appliance}_operation_time"]
        delay = survey[f"{appliance}_delay_time"]
        if operation in operation_weights:
            probabilities[f"{appliance}_operation_shift_probability"] = operation_weights[operation]
        sources[f"{appliance}_operation"] = "survey" if operation in operation_weights else "fitted missing/unknown"
        deadlines[appliance] = delay_limits.get(delay, 1440)
        sources[f"{appliance}_delay"] = "survey" if delay in delay_limits else "fitted missing/unknown"
        if delay in delay_limits:
            active = {45: 0, 240: 1, 1440: 2}[deadlines[appliance]]
            for rank, duration in enumerate(durations):
                probabilities[f"{appliance}_delay_{duration}_probability"] = float(rank == active)
    return probabilities, deadlines, sources


def render_day(sim, rng):
    from household_simulator.engine import energy_load_simulation as energy

    programs = {}
    sample = energy.sample_cycle_duration_and_power_kw

    def record(appliance, rng, fallback_power_kw):
        program = sample(appliance, rng, fallback_power_kw)
        if appliance in programs:
            raise ValueError(f"Multiple fitted {appliance} cycles in one day.")
        programs[appliance] = program
        return program

    with patch.object(energy, "sample_cycle_duration_and_power_kw", record):
        load, *_ = energy.simulate_household_half_hour_load(0, sim, rng)
    tails = {}
    for appliance, (duration, power_kw) in programs.items():
        values = load[f"{appliance}_kw"].to_numpy()
        if values[-1] <= 0:
            continue
        (start, end), = energy.active_hour_blocks(values > 1e-10)
        elapsed = (end - start) * 15
        tail = []
        while elapsed < duration:
            active = min(15.0, duration - elapsed)
            progress = (elapsed + active / 2) / duration
            tail.append(power_kw * energy.cycle_phase_multiplier(appliance, progress) * active / 15)
            elapsed += active
        if tail:
            tails[appliance] = tail
    return load, tails


def carry_tails(loads, tails):
    repairs = {}
    for boundary, appliance, extra in tails:
        if boundary == len(loads):
            continue  # The final simulated day has a two-hour buffer after the study.
        stop = boundary + len(extra)
        column = f"{appliance}_kw"
        destination = loads.loc[boundary:stop - 1, column]
        if len(destination) != len(extra) or (destination > 0).any():
            raise RuntimeError(f"Fitted {appliance} tail conflicts with subsequent service.")
        if loads.at[stop, column] > 0:
            raise RuntimeError(f"Adjacent fitted {appliance} cycles need separate ledger entries.")
        loads.loc[boundary:stop - 1, column] = extra
        loads.loc[boundary:stop - 1, f"{appliance}_kwh"] = np.array(extra) / 4
        if not appliance.startswith("shared_"):
            loads.loc[boundary:stop - 1, "total_kw"] += extra
            loads.loc[boundary:stop - 1, "total_kwh"] += np.array(extra) / 4
        repairs[(boundary, appliance)] = stop
    loads.attrs["cross_midnight_repair"] = repairs


def replay(household_id, features, survey, models):
    from household_simulator.engine.appliance_simulation import simulate_all_appliances
    from household_simulator.engine.config import APPLIANCE_COUNT_COLS, APPLIANCE_USAGE_COLS
    from household_simulator.engine.energy_load_simulation import _simulate_kwargs
    from household_simulator.engine.pipeline_simulate import simulate_one_household
    from household_simulator.flexibility import APPLIANCES

    frame = features.reset_index(drop=True)
    kwargs = _simulate_kwargs(models)
    first = simulate_one_household(0, frame, seed=seed_for(household_id, "stock"), **kwargs)
    fixed, sources = stock_and_habits(first["sim_row"], survey, APPLIANCE_COUNT_COLS, APPLIANCE_USAGE_COLS)
    days = []
    tails = []
    for day, date in enumerate(pd.date_range(START.normalize(), END.normalize()), start=1):
        date_key = date.date().isoformat()
        sim = simulate_one_household(0, frame, seed=seed_for(household_id, "behavior", date_key), **kwargs)
        sim["sim_row"] = fixed.copy()
        sim["app_use"] = simulate_all_appliances(
            sim["sim_row"], sim["act_seqs"], sim["occ_24"],
            np.random.default_rng(seed_for(household_id, "appliance_events", date_key)))
        load, tail = render_day(sim, np.random.default_rng(seed_for(household_id, "load_shape", date_key)))
        tails.extend((day * len(load), appliance, extra) for appliance, extra in tail.items())
        load.insert(0, "day", day)
        days.append(load)
    loads = pd.concat(days, ignore_index=True).fillna(0)
    for appliance in APPLIANCES:
        if f"{appliance}_kw" not in loads:
            loads[f"{appliance}_kw"] = 0.0
    carry_tails(loads, tails)
    # Hourly fitted sleep was occupancy-masked before jitter refined the
    # at-home transitions. A sleeping-at-home flag follows that final mask.
    loads["sleeping"] = loads["sleeping"] * loads["occupancy"]
    return loads, fixed, sources


def groups_in_event(cycles):
    from household_simulator.flexibility import _groups

    starts = _groups(cycles, EVENT_FIRST, EVENT_STOP)
    running = [[cycle] for cycle in cycles if cycle["start"] < EVENT_FIRST < cycle["end"]]
    # A washer begun before the event is immovable. Its downstream dryer can
    # still wait after the original transfer if its own start is inside the event.
    return [(f"g{group[0]['id']}", group) for group in running + starts]


def first_shift(loads, baseline, scheduled, group, fixed_laundry, deadlines):
    if any(cycle["start"] < EVENT_FIRST for cycle in group):
        return None, "already_running_or_chain_started"
    if any(cycle["meter"] == "shared_laundry" for cycle in group):
        return None, "shared_reservation_locked"
    if fixed_laundry and any(cycle["appliance"] in ("washer", "dryer") for cycle in group):
        return None, "fixed_laundry_schedule"
    if any(cycle["touches_day_boundary"] for cycle in group):
        return None, "ambiguous_day_boundary"
    candidate = scheduled.copy()
    for cycle in group:
        candidate[cycle["start"]:cycle["end"], cycle["channel"]] = 0
    max_steps = min(deadlines[cycle["appliance"]] // 15 for cycle in group)
    for delay in range(EVENT_STOP - group[0]["start"], max_steps + 1):
        feasible = True
        for cycle in group:
            start, end = cycle["start"] + delay, cycle["end"] + delay
            if (end > len(TIMES) or loads.at[start, "occupancy"] != 1
                    or loads.at[start, "sleeping"] != 0
                    or np.any(candidate[start:end, cycle["channel"]] > 1e-10)):
                feasible = False
                break
        if feasible:
            for cycle in group:
                start, end, channel = cycle["start"], cycle["end"], cycle["channel"]
                candidate[start + delay:end + delay, channel] = baseline[start:end, channel]
            return (delay, candidate), "feasible"
    return None, "no_awake_slot_within_delay_and_horizon"


def reported_control(appliance, survey):
    column = "dishwasher_control" if appliance == "dishwasher" else f"{appliance}_delay_control"
    value = survey.get(column)
    return value if isinstance(value, str) else ""


def read_action(group_id, group, delay, deadlines, survey):
    cycles = [{
        "cycle_id": str(cycle["id"]), "appliance": cycle["appliance"],
        "baseline_start": stamp(cycle["start"]), "baseline_end": stamp(cycle["end"]),
        "shifted_start": stamp(cycle["start"] + delay), "shifted_end": stamp(cycle["end"] + delay),
        "start_deadline": stamp(cycle["start"] + deadlines[cycle["appliance"]] // 15),
        "kwh": cycle["kwh"],
        "reported_control": reported_control(cycle["appliance"], survey),
    } for cycle in group]
    final = max(cycle["end"] for cycle in group)
    return {
        "group_id": group_id, "meter": group[0]["meter"], "delay_minutes": delay * 15,
        "completion_delay_minutes": delay * 15, "baseline_completion": stamp(final),
        "shifted_completion": stamp(final + delay), "cycles": cycles,
    }


def make_options(household_id, loads, fixed, probabilities, deadlines, survey):
    from household_simulator.flexibility import APPLIANCES, _response_probability, extract_cycles

    baseline = loads[[f"{appliance}_kw" for appliance in APPLIANCES]].to_numpy(copy=True)
    raw_cycles = extract_cycles(loads)
    repairs = loads.attrs.get("cross_midnight_repair", {})
    cycles = []
    for cycle in raw_cycles:
        if (cycle["start"], cycle["appliance"]) in repairs:
            continue
        key = (cycle["end"], cycle["appliance"])
        cycle["cross_midnight_tail_restored"] = key in repairs
        if key in repairs:
            cycle["end"] = repairs[key]
            cycle["touches_day_boundary"] = False
            cycle["kwh"] = baseline[cycle["start"]:cycle["end"], APPLIANCES.index(cycle["appliance"])].sum() / 4
        cycles.append(cycle)
    for cycle in cycles:
        cycle["channel"] = APPLIANCES.index(cycle["appliance"])
    groups = groups_in_event(cycles)
    locked = fixed["fixed_time_use_washer_dryer"] == "Yes"
    overall = probabilities["overall_participation_probability"]
    event_date = EVENT_START.date().isoformat()
    overall_draw = np.random.default_rng(seed_for(household_id, "invitation", event_date)).random()
    voluntary_profile = baseline.copy()
    accepted = []
    audit = []
    private_status = {}
    for group_id, group in groups:
        separate, coordinated_status = first_shift(loads, baseline, baseline, group, locked, deadlines)
        conditional_probability = 0.0
        if separate:
            conditional_probability = _response_probability(group, probabilities, separate[0] / 4)
            if overall <= 0:
                coordinated_status = "overall_stated_refusal"
            elif conditional_probability <= 0:
                coordinated_status = "appliance_stated_refusal"
        if group[0]["meter"] == "household":
            private_status[group_id] = coordinated_status
        result, status = first_shift(loads, baseline, voluntary_profile, group, locked, deadlines)
        probability = 0.0
        response_draw = np.random.default_rng(
            seed_for(household_id, f"response:{group_id}", event_date)).random()
        if result:
            delay, candidate = result
            probability = _response_probability(group, probabilities, delay / 4)
            if overall_draw >= overall:
                status = "household_declined"
            elif response_draw >= probability:
                status = "appliance_declined"
            else:
                voluntary_profile = candidate
                accepted.append(read_action(group_id, group, delay, deadlines, survey))
                status = "shifted"
        audit.append({
            "household_id": household_id, "group_id": group_id, "status": status,
            "coordinated_status": coordinated_status, "meter": group[0]["meter"],
            "conditional_acceptance_probability": conditional_probability,
            "cycle_ids": json.dumps([cycle["id"] for cycle in group]), "overall_probability": overall,
            "overall_draw": overall_draw, "response_probability": probability, "response_draw": response_draw,
            "first_feasible_start_delay_minutes": None if not result else result[0] * 15,
        })

    options = [(baseline, [])]
    # Try every group subset with the same chronological first-slot rule as the
    # sampled invitation. Coordinated options are conditional on accepting that shift.
    discretionary = [(group_id, group) for group_id, group in groups
                     if all(EVENT_FIRST <= cycle["start"] and cycle["meter"] == "household"
                            for cycle in group)]
    if overall > 0:
        for size in range(1, len(discretionary) + 1):
            for subset in itertools.combinations(discretionary, size):
                profile = baseline.copy()
                actions = []
                for group_id, group in subset:
                    result, _ = first_shift(loads, baseline, profile, group, locked, deadlines)
                    if not result or _response_probability(group, probabilities, result[0] / 4) <= 0:
                        break
                    delay, profile = result
                    actions.append(read_action(group_id, group, delay, deadlines, survey))
                else:
                    options.append((profile, actions))
    if not any(actions == accepted for _, actions in options):
        raise RuntimeError("Sampled appliance response is missing from the feasible menu.")

    rows = []
    values = []
    for index, (option, actions) in enumerate(options):
        if not np.allclose(option.sum(axis=0), baseline.sum(axis=0), rtol=0, atol=1e-10):
            raise RuntimeError("A full appliance cycle lost energy.")
        private_delta = (option[:, :3] - baseline[:, :3]).sum(axis=1)
        private_meter = loads["total_kw"].to_numpy() + private_delta
        outside_meter = option[:, 3:].sum(axis=1)
        wet = option[:, :3].sum(axis=1)
        private_gain = (private_meter - wet) * BASE_SENSIBLE_FRACTION + wet * WET_SENSIBLE_FRACTION
        watt = np.column_stack([private_meter, outside_meter, private_gain, np.zeros(len(loads))]) * 1000
        values.append(np.column_stack([watt, loads[["occupancy", "sleeping"]]])[:len(TIMES)])
        rows.append({
            "household_id": household_id, "variant_id": f"{household_id}:a{index:02d}",
            "is_baseline": index == 0, "is_voluntary": actions == accepted,
            "action_count": len(actions), "actions_json": json.dumps(actions, allow_nan=False),
            "household_size": int(survey["Total_number_members"]),
            "event_private_group_count": len(private_status),
            "qualifying_private_group_count": sum(
                status != "already_running_or_chain_started" for status in private_status.values()),
            "eligible_private_group_count": sum(status == "feasible" for status in private_status.values()),
            "private_group_statuses_json": json.dumps(private_status),
        })
    for cycle in cycles:
        cycle["household_id"] = household_id
        cycle["cycle_id"] = str(cycle["id"])
        cycle["start_time"] = stamp(cycle["start"])
        cycle["end_time"] = stamp(cycle["end"])
        first, stop = max(cycle["start"], EVENT_FIRST), min(cycle["end"], EVENT_STOP)
        cycle["event_kwh"] = baseline[first:stop, cycle["channel"]].sum() / 4
    return rows, values, cycles, audit


def prepare(root, output):
    simulator = root / "household_energy_simulator"
    sys.path.insert(0, str(simulator))
    from household_simulator.dr_predict import build_dr_probability_table
    from household_simulator.inputs import load_households
    from household_simulator.models import load_models

    households, survey = input_tables(root)
    models = load_models()
    rows, values, cycles, audit, sources = [], [], [], [], []
    for household_id in households.index:
        with tempfile.NamedTemporaryFile(suffix=".csv") as temp:
            households.loc[[household_id]].reset_index().to_csv(temp.name, index=False)
            _, features = load_households(temp.name, models)
        loads, fixed, stock_sources = replay(household_id, features, survey.loc[household_id], models)
        population = pd.DataFrame([fixed], index=[household_id])
        fitted = build_dr_probability_table(population).iloc[0]
        probabilities, deadlines, response_sources = observed_response(fitted, survey.loc[household_id])
        options, profiles, household_cycles, decisions = make_options(
            household_id, loads, fixed, probabilities, deadlines, survey.loc[household_id])
        rows.extend(options)
        values.extend(profiles)
        cycles.extend(household_cycles)
        audit.extend(decisions)
        for column, source in {**stock_sources, **response_sources}.items():
            if column in fixed:
                value = fixed[column]
            elif column == "overall_participation":
                value = probabilities["overall_participation_probability"]
            elif column.endswith("_operation"):
                value = probabilities[f"{column}_shift_probability"]
            else:
                appliance = column.removesuffix("_delay")
                value = json.dumps({"cap_minutes": deadlines[appliance], **{
                    name: probabilities[f"{appliance}_delay_{name}_probability"]
                    for name in ("less_1h", "few_hours", "one_day")}})
            sources.append({"household_id": household_id, "field": column, "value": value, "source": source})
        print(f"Appliance replay {household_id}: {len(options)} variants", flush=True)
    profiles = np.array(values)
    if not np.isfinite(profiles).all() or (profiles < -1e-8).any():
        raise RuntimeError("Invalid appliance profile.")
    output.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(output / "appliance_profiles.npz", values=profiles, channels=CHANNELS,
                        timestamps=np.array([t.isoformat() for t in TIMES]),
                        variant_id=np.array([r["variant_id"] for r in rows]))
    for name, table in [("options", rows), ("cycles", cycles), ("decisions", audit), ("sources", sources)]:
        pd.DataFrame(table).to_csv(output / f"appliance_{name}.csv", index=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.source_root.resolve(), args.output_dir.resolve())


if __name__ == "__main__":
    main()
