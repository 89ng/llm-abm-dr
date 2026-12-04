"""Generate civil-time appliance baselines for the paired two-week study."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache, wraps
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import numpy as np
import pandas as pd

from prepare_joint_appliances import (
    BASE_SENSIBLE_FRACTION, CHANNELS, DEVICES, WET_SENSIBLE_FRACTION,
    input_tables, observed_response, seed_for, stock_and_habits,
)

SEASONS = {"winter": "2025-01-01", "spring": "2025-04-02"}
TIMEZONE = "Europe/Zurich"
STEPS_PER_DAY = 96
WARMUP_DAYS = 14
EVALUATION_DAYS = 7
FOLLOWUP_DAYS = 3
DAYS = WARMUP_DAYS + EVALUATION_DAYS + FOLLOWUP_DAYS
WET_CHANNELS = (*DEVICES, "shared_washer", "shared_dryer")
CYCLE_COLUMNS = (
    "id", "cycle_id", "household_id", "appliance", "channel", "meter", "day",
    "start", "end", "start_time", "end_time", "kwh", "full_cycle_kwh",
    "requested_start", "baseline_queue_delay_steps", "predecessor_cycle_id",
    "touches_day_boundary", "cross_midnight_tail_restored",
)
STOCK_SEED = "stock"


def times_for(season):
    return pd.date_range(SEASONS[season], periods=DAYS * STEPS_PER_DAY + 1, freq="15min", tz=TIMEZONE)


def daily_seed(household_id, repeat, stream, date):
    # Repeat zero preserves the earlier January replay's stochastic streams.
    return seed_for(household_id, stream if repeat == 0 else f"{stream}:r{repeat:03d}", date)


def cache_prediction(model, name):
    original = getattr(model, name)
    cache = {}

    @wraps(original)
    def wrapped(frame):
        # iloc boxes numeric values alongside str exactly as pandas did for the fitted input.
        key = tuple(frame.columns), tuple(str(dtype) for dtype in frame.dtypes), tuple(
            "<missing>" if pd.isna(value) else value for value in frame.iloc[0]
        )
        if len(frame) != 1:
            return original(frame)
        if key not in cache:
            cache[key] = original(frame)
        return cache[key]

    setattr(model, name, wrapped)


def install_prediction_caches(models):
    cache_prediction(models["gmm_pipe"], "predict")
    for model in (*models["stock_models"].values(), *models["usage_models"].values(),
                  models["washer_dryer_shared_model"], models["fixed_time_washer_dryer_model"]):
        if model is not None:
            cache_prediction(model, "predict_proba")
    for activity in models["ctvmm_models"].values():
        install_activity_cache(activity)


def install_activity_cache(activity):
    static_features = tuple(key for key in activity.features if key not in {"hour", "state_t"})

    @lru_cache(maxsize=None)
    def probabilities(values):
        features = dict(zip(static_features, values, strict=True))
        frame = pd.DataFrame(
            [{**features, "state_t": previous, "hour": int(hour)}
             for hour in activity.hours for previous in (0, 1)]
        )
        for column in activity.categorical:
            frame[column] = frame[column].astype(str).replace("nan", "Unknown")
        return activity.model.predict_proba(frame[activity.features], thread_count=1)[:, 1].reshape(-1, 2)

    def simulate(row, rng):
        features = tuple(row.get(key, np.nan) for key in static_features)
        transition = probabilities(tuple(np.nan if pd.isna(v) else v for v in features))
        previous = 0
        sequence = []
        for row in transition:
            probability = float(row[previous])
            previous = int(rng.choice([0, 1], p=[1 - probability, probability]))
            sequence.append(previous)
        return np.array(sequence, dtype=int)

    activity.simulate = simulate


def render_day(sim, rng):
    from household_simulator.engine import energy_load_simulation as energy

    programs = {}
    selected = {}
    pending = None
    sample = energy.sample_cycle_duration_and_power_kw

    def sample_program(appliance, rng, fallback_power_kw):
        nonlocal pending
        program = sample(appliance, rng, fallback_power_kw)
        if appliance in programs:
            raise ValueError(f"Multiple {appliance} programs from a single fitted household day")
        programs[appliance] = program
        pending = appliance
        return program

    def record_choice(choose, followup):
        @wraps(choose)
        def wrapped(*args, **kwargs):
            nonlocal pending
            start = choose(*args, **kwargs)
            if pending is not None and start is not None:
                selected[pending] = start
            if start is not None or not followup:
                pending = None
            return start
        return wrapped

    with (
        patch.object(energy, "sample_cycle_duration_and_power_kw", sample_program),
        patch.object(energy, "choose_event_start_interval",
                     record_choice(energy.choose_event_start_interval, False)),
        patch.object(energy, "choose_followup_event_start_interval",
                     record_choice(energy.choose_followup_event_start_interval, True)),
    ):
        load, *_ = energy.simulate_household_half_hour_load(0, sim, rng)
    profile_w = np.array([
        load["total_kw"].to_numpy() * 1000,
        load["occupancy"].to_numpy(),
        (load["occupancy"] * load["sleeping"]).to_numpy(),
    ]).T
    wet_w = load.reindex(columns=[f"{a}_kw" for a in WET_CHANNELS], fill_value=0.0).to_numpy() * 1000
    cycles = []
    for channel, appliance in enumerate(WET_CHANNELS):
        raw = wet_w[:, channel]
        active = np.flatnonzero(raw > 1e-7)
        if appliance not in selected:
            if len(active):
                raise RuntimeError(f"Fitted {appliance} draw has no traced start")
            continue
        duration, kw = programs[appliance]
        start = int(active[0]) if len(active) else selected[appliance]
        if not len(active):
            # A dryer can be placed entirely beyond midnight by the fitted washer hand-off.
            washer = appliance.replace("dryer", "washer")
            if not appliance.endswith("dryer") or washer not in selected:
                raise RuntimeError(f"Fitted {appliance} draw disappeared before midnight")
            washer_active = np.flatnonzero(wet_w[:, WET_CHANNELS.index(washer)] > 1e-7)
            if not len(washer_active):
                raise RuntimeError(f"Fitted {appliance} has no washer draw")
            transfer = int(np.ceil(energy.DRYER_TRANSFER_DELAY_MINUTES / 15))
            start = max(start, int(washer_active[-1]) + 1 + transfer)
            if start < STEPS_PER_DAY:
                raise RuntimeError(f"Fitted {appliance} disappeared despite room for a start")
        values = []
        elapsed = 0.0
        while elapsed < duration:
            span = min(15.0, duration - elapsed)
            midpoint = min(1.0, (elapsed + span / 2) / duration)
            interval_kwh = kw * energy.cycle_phase_multiplier(appliance, midpoint) * span / 60
            values.append(interval_kwh / 0.25 * 1000)
            elapsed += span
        overlap = max(0, min(STEPS_PER_DAY - start, len(values)))
        if not np.allclose(values[:overlap], raw[start:start + overlap], rtol=0, atol=1e-8):
            raise RuntimeError(f"Traced {appliance} draw differs from fitted profile")
        if len(active) != overlap or len(active) and active[-1] != start + overlap - 1:
            raise RuntimeError(f"Traced {appliance} support differs from fitted profile")
        cycles.append((channel, start, np.asarray(values)))
    # Keep original meter rounding during the unchanged portion of each cycle.
    return profile_w, wet_w, cycles


def serialize_cycle(household_id, cycle_id, predecessor, times, channel, day,
                    requested, start, end, watts):
    appliance = WET_CHANNELS[channel]
    clipped_end = min(end, len(times) - 1)
    return {
        "id": cycle_id, "cycle_id": str(cycle_id), "household_id": household_id,
        "appliance": appliance, "channel": channel,
        "meter": "shared_laundry" if appliance.startswith("shared_") else "household",
        "day": day + 1, "start": start, "end": clipped_end,
        "start_time": times[start].isoformat(), "end_time": times[clipped_end].isoformat(),
        "kwh": float(watts[:clipped_end - start].sum() / 4000),
        "full_cycle_kwh": float(watts.sum() / 4000), "requested_start": requested,
        "baseline_queue_delay_steps": start - requested, "predecessor_cycle_id": predecessor,
        "touches_day_boundary": end > clipped_end,
        "cross_midnight_tail_restored": (start // STEPS_PER_DAY != (end - 1) // STEPS_PER_DAY
                                          or start // STEPS_PER_DAY > day),
    }


def assemble_days(household_id, times, daily):
    from household_simulator.engine import energy_load_simulation as energy

    day_values, day_wet, jobs = zip(*daily, strict=True)
    history = np.concatenate(day_values)
    raw_wet = np.concatenate(day_wet)
    wet = np.zeros_like(raw_wet)
    reservation_end = np.zeros(len(WET_CHANNELS), dtype=int)
    rows = []
    boundary_jobs = []
    fitted_kwh = 0.0
    cycle_id = -1
    awake_at_home = np.flatnonzero((history[:, 1] == 1) & (history[:, 2] == 0))
    transfer = int(np.ceil(energy.DRYER_TRANSFER_DELAY_MINUTES / 15))
    for day, day_jobs in enumerate(jobs):
        washer = {}
        for channel, local_start, watts in day_jobs:
            cycle_id += 1
            energy_kwh = float(watts.sum() / 4000)
            fitted_kwh += energy_kwh
            requested = day * STEPS_PER_DAY + local_start
            earliest = max(requested, int(reservation_end[channel]))
            predecessor = None
            name = WET_CHANNELS[channel]
            if name.endswith("dryer") and name.replace("dryer", "washer") in washer:
                predecessor, washer_end = washer[name.replace("dryer", "washer")]
                earliest = max(earliest, washer_end + transfer)
            vacancy_index = np.searchsorted(awake_at_home, earliest)
            if vacancy_index == len(awake_at_home):
                # Keep the sampled work in an explicit boundary ledger when the next
                # manual start falls beyond the fixed release.
                boundary_jobs.append({
                    "household_id": household_id, "cycle_id": cycle_id, "appliance": name,
                    "requested_start": requested, "earliest_possible_start": earliest,
                    "full_cycle_kwh": energy_kwh, "predecessor_cycle_id": predecessor,
                })
                reservation_end[channel] = max(earliest, len(history)) + len(watts)
                if name.endswith("washer"):
                    washer[name] = cycle_id, int(reservation_end[channel])
                continue
            start = int(awake_at_home[vacancy_index])
            end = start + len(watts)
            reservation_end[channel] = end
            clipped_end = min(end, len(history))
            wet[start:clipped_end, channel] = watts[:clipped_end - start]
            if name.endswith("washer"):
                washer[name] = cycle_id, end
            rows.append(serialize_cycle(
                household_id, cycle_id, predecessor, times, channel, day, requested, start, end, watts,
            ))
    private_wet = wet[:, :3].sum(axis=1)
    private_meter = history[:, 0] + (wet[:, :3] - raw_wet[:, :3]).sum(axis=1)
    gain = (private_meter - private_wet) * BASE_SENSIBLE_FRACTION + private_wet * WET_SENSIBLE_FRACTION
    values = np.column_stack((private_meter, wet[:, 3:].sum(axis=1), gain, np.zeros(len(history)), history[:, 1:]))
    if not np.isfinite(values).all() or np.min(values) < -1e-7:
        raise RuntimeError(f"Invalid baseline for household {household_id}")
    for column in range(len(WET_CHANNELS)):
        ledger_kwh = sum(cycle["kwh"] for cycle in rows if cycle["channel"] == column)
        np.testing.assert_allclose(wet[:, column].sum() / 4000, ledger_kwh, rtol=0, atol=1e-9)
    np.testing.assert_allclose(
        sum(cycle["full_cycle_kwh"] for cycle in rows + boundary_jobs), fitted_kwh, rtol=0, atol=1e-9,
    )
    if any(job["requested_start"] < (WARMUP_DAYS + EVALUATION_DAYS) * STEPS_PER_DAY
           for job in boundary_jobs):
        raise RuntimeError(f"Warm-up or evaluation work remains unstarted after recovery for {household_id}")
    return values, wet, rows, boundary_jobs


def init_worker(root):
    sys.path.insert(0, str(root / "household_energy_simulator"))


@dataclass(frozen=True)
class FixedCluster:
    cluster: int

    def predict(self, frame):
        return np.full(len(frame), self.cluster, dtype=int)


def daily_behavior_kwargs(date, kwargs, weekday_kwargs):
    return weekday_kwargs if date.weekday() < 5 else kwargs


def worker(root, household_id, tasks, households, survey, weekday_cluster=None):
    from household_simulator.dr_predict import build_dr_probability_table
    from household_simulator.engine.appliance_simulation import simulate_all_appliances
    from household_simulator.engine.config import APPLIANCE_COUNT_COLS, APPLIANCE_USAGE_COLS
    from household_simulator.engine.energy_load_simulation import _simulate_kwargs
    from household_simulator.engine.pipeline_simulate import simulate_one_household
    from household_simulator.inputs import load_households
    from household_simulator.models import load_models

    models = load_models()
    if os.environ.get("STUDY_UNCACHED_MODELS") != "1":
        install_prediction_caches(models)
    with tempfile.NamedTemporaryFile(suffix=".csv") as temp:
        households.reset_index().to_csv(temp.name, index=False)
        _, features = load_households(temp.name, models)
    frame = features.reset_index(drop=True)
    kwargs = _simulate_kwargs(models)
    first = simulate_one_household(0, frame, seed=seed_for(household_id, STOCK_SEED), **kwargs)
    fixed, stock_sources = stock_and_habits(first["sim_row"], survey, APPLIANCE_COUNT_COLS, APPLIANCE_USAGE_COLS)
    weekday_kwargs = kwargs
    weekday_fixed = fixed
    if weekday_cluster is not None:
        weekday_kwargs = {**kwargs, "gmm_pipe": FixedCluster(weekday_cluster)}
        weekday_fixed = fixed.copy()
        weekday_fixed["gmm_labels"] = weekday_cluster
    fitted = build_dr_probability_table(pd.DataFrame([fixed], index=[household_id])).iloc[0]
    probabilities, deadlines, response_sources = observed_response(fitted, survey)
    metadata = {
        "fixed_laundry": fixed["fixed_time_use_washer_dryer"] == "Yes",
        "shared_laundry": fixed["washer_dryer_shared"] == "Yes",
        "household_size": int(survey["Total_number_members"]),
        "gmm_cluster": int(first["gmm_pred"]),
        "fixed": fixed[list(stock_sources)].where(pd.notna(fixed[list(stock_sources)]), None).to_dict(),
        "probabilities": probabilities.to_dict(),
        "deadlines": deadlines,
        "survey": {str(key): value for key, value in survey.items()
                   if (str(key).startswith(DEVICES) or key == "willingness_DR") and pd.notna(value)},
        "stock_sources": stock_sources,
        "response_sources": response_sources,
    }
    if weekday_cluster is not None:
        metadata["weekday_cluster_override"] = weekday_cluster
    runs = {}
    for season, repeat in tasks:
        times = times_for(season)
        daily = []
        for day in range(DAYS):
            day_date = times[day * STEPS_PER_DAY].date()
            date = day_date.isoformat()

            def seed(stream):
                return daily_seed(household_id, repeat, stream, date)

            behavior_kwargs = daily_behavior_kwargs(day_date, kwargs, weekday_kwargs)
            sim = simulate_one_household(0, frame, seed=seed("behavior"), **behavior_kwargs)
            sim["sim_row"] = weekday_fixed if behavior_kwargs is weekday_kwargs else fixed
            sim["app_use"] = simulate_all_appliances(
                sim["sim_row"], sim["act_seqs"], sim["occ_24"], np.random.default_rng(seed("appliance_events")),
            )
            daily.append(render_day(sim, np.random.default_rng(seed("load_shape"))))
        runs[(season, repeat)] = assemble_days(household_id, times, daily)
    print(f"Appliance baseline {household_id}: {len(runs)} replays", flush=True)
    return household_id, metadata, runs


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_legacy(root, ids, values):
    original = root / "outputs/joint_evening_2026-11-28/inputs"
    options = pd.read_csv(original / "appliance_options.csv", dtype={"household_id": str})
    with np.load(original / "appliance_profiles.npz") as source:
        lookup = dict(zip(source["variant_id"], source["values"], strict=True))
        baseline = options[options["is_baseline"]].set_index("household_id")
        expected = np.stack([lookup[baseline.loc[i, "variant_id"]] for i in ids])
        np.testing.assert_array_equal(values[:, :expected.shape[1], 4:], expected[:, :, 4:])
        return {
            "original_compared_steps": expected.shape[1],
            "original_profiles_sha256": fingerprint(original / "appliance_profiles.npz"),
            "original_occupancy_sleep_match": True,
        }


def prepare(root, output, seasons, repeats, workers, weekday_cluster=None):
    households, survey = input_tables(root)
    ids = list(households.index)
    tasks = [(season, repeat) for season in seasons for repeat in repeats]
    gathered = {}
    init_worker(root)
    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(worker, root, household_id, tasks,
                            households.loc[[household_id]], survey.loc[household_id], weekday_cluster)
            for household_id in ids
        ]
        for future in futures:
            household_id, metadata, runs = future.result()
            gathered[household_id] = metadata, runs
    shared_metadata = {hh: gathered[hh][0] for hh in ids}
    raw = root / "data/local/raw/households"
    provenance = {
        name: fingerprint(path) for name, path in {
            "household_source_sha256": raw / "hvac_flexibility_household_dataset.csv",
            "survey_source_sha256": raw / "data_survey_for_llm.csv",
            "crosswalk_sha256": root / "data/local/derived/entity_crosswalk.csv",
            "fitted_models_manifest_sha256": root / "household_energy_simulator/model_manifest.json",
        }.items()
    }
    for season, repeat in tasks:
        results = [gathered[hh][1][(season, repeat)] for hh in ids]
        values = np.stack([result[0] for result in results])
        wet = np.stack([result[1] for result in results])
        legacy = {}
        if weekday_cluster is None and (season, repeat) == ("winter", 0):
            legacy = verify_legacy(root, ids, values)
        target = output / season / f"r{repeat:03d}"
        target.mkdir(parents=True, exist_ok=True)
        times = times_for(season)
        np.savez_compressed(target / "baseline.npz", values=values, wet_w=wet, channels=CHANNELS,
                            wet_channels=WET_CHANNELS, household_id=np.asarray(ids),
                            timestamps=np.asarray([t.isoformat() for t in times[:-1]]))
        cycles = [cycle for result in results for cycle in result[2]]
        boundary_jobs = [job for result in results for job in result[3]]
        pd.DataFrame(cycles, columns=CYCLE_COLUMNS).to_csv(target / "cycles.csv", index=False)
        pd.DataFrame(boundary_jobs, columns=[
            "household_id", "cycle_id", "appliance", "requested_start", "earliest_possible_start",
            "full_cycle_kwh", "predecessor_cycle_id",
        ]).to_csv(target / "boundary_jobs.csv", index=False)
        delayed = [cycle for cycle in cycles if cycle["baseline_queue_delay_steps"] > 0]
        (target / "household_metadata.json").write_text(
            json.dumps(shared_metadata, indent=2, allow_nan=False) + "\n")
        manifest = {
            "profile_axes": ["household_id", "timestamp", "channel"],
            "power_unit": "W", "step_minutes": 15, "timezone": TIMEZONE,
            "start_inclusive": times[0].isoformat(), "stop_exclusive": times[-1].isoformat(),
            "evaluation_first": WARMUP_DAYS * STEPS_PER_DAY,
            "evaluation_stop": (WARMUP_DAYS + EVALUATION_DAYS) * STEPS_PER_DAY,
            "season": season, "repeat": repeat, "master_seed": 42,
            "behavior": "Pinned fitted daily model and prior lighting configuration; daily random draws use household ID and civil date.",
            "stock": "Same corrected survey/model stock and usage across dates, seasons and repeats.",
            "shared_laundry": "Outside the private electricity meter and private zone internal gains.",
            "cycle_energy": "Full sampled profiles preserve phase across midnight; the release boundary clips any exterior recovery suffix.",
            "baseline_start_rule": "The earliest occupied and awake interval at or after the fitted start, available appliance and washer transfer where applicable. Applies to private and shared devices.",
            "baseline_delayed_cycle_count": len(delayed),
            "baseline_delayed_fixed_or_shared_cycle_count": sum(
                c["meter"] == "shared_laundry" or (
                    c["appliance"] in {"washer", "dryer"} and shared_metadata[c["household_id"]]["fixed_laundry"]
                ) for c in delayed
            ),
            "baseline_total_delay_minutes": 15 * sum(c["baseline_queue_delay_steps"] for c in delayed),
            "baseline_max_delay_minutes": 15 * max(
                (c["baseline_queue_delay_steps"] for c in delayed), default=0
            ),
            "exterior_unstarted_cycle_count": len(boundary_jobs),
            "exterior_unstarted_cycle_kwh": sum(c["full_cycle_kwh"] for c in boundary_jobs),
            "exterior_running_cycle_kwh": sum(c["full_cycle_kwh"] - c["kwh"] for c in cycles),
            **provenance, **legacy,
        }
        (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"Appliance release {season}/r{repeat:03d}: {target}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--season", choices=SEASONS, action="append")
    parser.add_argument("--repeat", type=int, choices=range(10), action="append")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--weekday-cluster", type=int, help="Override the fitted GMM cluster on weekdays")
    args = parser.parse_args(argv)
    root = args.source_root.resolve()
    output = args.output_dir.resolve()
    original = (root / "outputs/joint_weeks_2026-11-28/appliance").resolve()
    if args.weekday_cluster is not None and output == original:
        parser.error("--weekday-cluster requires an --output-dir outside the original appliance release")
    prepare(root, output, args.season or list(SEASONS), args.repeat or list(range(10)),
            args.workers, args.weekday_cluster)


if __name__ == "__main__":
    main()
