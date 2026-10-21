"""Render paired study results without changing the simulation or its metrics.

Distributions describe conditional stochastic repeats and the selected household
sample. They are not population confidence intervals. Warmup is excluded by the
metrics module; plots retain both absolute arms and explicit paired differences.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import yaml

from .metrics import CARRIERS, write_csv

MODE_NAMES = {
    "ideal_room_tracking": "Ideal room tracking",
    "wcc_fixed_terminal": "WCC: fixed terminal",
    "wcc_proportional_terminal": "WCC: proportional terminal",
    "wcc_hysteresis_terminal": "WCC: hysteresis terminal",
}
MODE_ORDER = list(MODE_NAMES)
_PROP = "wcc_proportional_terminal"


def scenario_key(row):
    """Scenario identity of a metric/result row.

    v2 matrices carry ``scenario_id`` (mode + terminal parameters); legacy
    v1 rows only carried the equipment mode and keep it as their key.
    """
    return row.get("scenario_id") or row["mode"]


def task_scenario(task):
    return task.get("scenario_id") or task["mode"]


def scenario_specs(matrix):
    """scenario_id -> frozen scenario spec; legacy matrices synthesize
    mode-only specs so every scenario identity stays explicit."""
    declared = matrix.get("scenarios") or {}
    specs = {sid: dict(spec) for sid, spec in declared.items()}
    for task in matrix["tasks"]:
        sid = task_scenario(task)
        if sid not in specs:
            specs[sid] = dict(task.get("scenario") or {"mode": task["mode"]})
    return specs


def scenario_label(spec, mode):
    """Reader-facing name; alpha identities stay distinct, never pooled."""
    eq = spec.get("equipment_scenario") if spec else None
    eq_tag = f" · {eq}" if eq not in (None, "observed") else ""
    if spec and spec.get("room_feedback_alpha") is not None:
        return f"WCC proportional · alpha = {spec['room_feedback_alpha']:g}{eq_tag}"
    return MODE_NAMES.get(mode, mode) + eq_tag


def scenario_order(spec, mode):
    """Proportional-alpha scenarios first (by alpha), ideal as reference,
    then remaining WCC structures."""
    if mode == _PROP:
        return (0, spec.get("room_feedback_alpha") or 0.0)
    return (1 + (MODE_ORDER.index(mode) if mode in MODE_ORDER else 9), 0.0)


def scenario_color(spec, mode):
    """Consistent alpha shades; ideal tracking uses a distinct grey."""
    if mode == _PROP:
        alpha = (spec or {}).get("room_feedback_alpha")
        if alpha is None:
            return "#245b85"
        # darker blue for stronger room feedback
        t = max(0.0, min(1.0, alpha))
        r = int(0x8f - (0x8f - 0x1a) * t)
        g = int(0xb8 - (0xb8 - 0x45) * t)
        b = int(0xcc - (0xcc - 0x70) * t)
        return f"#{r:02x}{g:02x}{b:02x}"
    if mode == "ideal_room_tracking":
        return "#3f4a54"
    return {"wcc_fixed_terminal": "#8a5b41",
            "wcc_hysteresis_terminal": "#926bae"}.get(mode, "#245b85")


def ordered_scenarios(matrix, rows):
    specs = scenario_specs(matrix)
    pairs = {}
    for row in rows:
        sid = scenario_key(row)
        pairs.setdefault(sid, row["mode"])
    return sorted(pairs, key=lambda sid: scenario_order(specs.get(sid) or {"mode": pairs[sid]}, pairs[sid]))


BLUE, RED, GREY = "#245b85", "#bd4b37", "#697680"
CARRIER_COLORS = dict(zip(CARRIERS, ("#007c91", "#b48a2c", "#8a5b41", "#926bae", "#51945b", "#d48152", "#626a75")))
NUMERIC_METRICS = ("thermal_kWh", "hvac_final_kWh", "hvac_final_known_kWh",
    "non_hvac_kWh",
    *[f"hvac_{c}_kWh" for c in CARRIERS], "occupied_cold_degree_hours",
    "occupied_hot_degree_hours", "occupied_degree_hours", "uncomfortable_occupied_s",
    "ordinary_requests", "ordinary_applied", "capacity_limited_h", "mean_temperature_C",
    "min_temperature_C", "max_temperature_C",
    "peak_heat_kW", "peak_hvac_electric_kW", "occupied_h",
    "storage_delta_kWh")

# Non-contiguous union aggregation: energies/integrals add, means are
# duration-weighted, extrema combine as min/max — never summed.
_UNION_MIN_KEYS = {"min_temperature_C"}
_UNION_MAX_KEYS = {"max_temperature_C", "peak_heat_kW",
                   "peak_hvac_electric_kW"}


def analysis_windows(matrix):
    """Window names to analyze, read from the frozen schedule — never the
    legacy 'event/recovery' enumeration. Synthetic unions are appended."""
    windows = list((matrix.get("windows") or {}).keys())
    if len([w for w in windows
            if w != "event" and is_event_window(w)]) > 1:
        windows.append("event_union")
    return windows


def is_event_window(name):
    return name == "event" or name.startswith("event_")


def _window_order_key(name):
    """Chronological sort key for schedule window names: event_i, gap_i,
    day_i order by their index; everything else sorts by name."""
    head, _, tail = name.partition("_")
    if head in ("event", "gap", "day") and tail.isdigit():
        return (head, int(tail))
    return ("", name)


def _union_pair_rows(rows, union_members, durations=None):
    """Synthesize one paired row per (task, household) over a non-
    contiguous union of windows. Energies, comfort integrals and counts
    add; mean temperature is duration-weighted (never an average of
    averages); null final energy stays null; boundary temperatures use
    the first member's start and the last member's end. The union row
    keeps the research identity shared by its members — a disagreement
    across member windows fails instead of silently merging."""
    grouped = defaultdict(list)
    for r in rows:
        if r["window"] in union_members:
            grouped[(r["task_id"], r["household_id"])].append(r)
    out = []
    sum_keys = [k for k in NUMERIC_METRICS
                if k not in ({"mean_temperature_C"}
                             | _UNION_MIN_KEYS | _UNION_MAX_KEYS)]
    extremum_keys = sorted(_UNION_MIN_KEYS | _UNION_MAX_KEYS)
    for (tid, hid), members in grouped.items():
        members.sort(key=lambda r: _window_order_key(r["window"]))
        m0 = members[0]
        row = {k: m0[k] for k in
               ("task_id", "household_id", "scenario_id", "mode",
                "replicate_id", "variant")}
        # Frozen research identity travels with the union row whenever
        # every member window declares it consistently.
        for field in ("thermal_recipe", "thermal_realization_id",
                      "thermal_profile_sha256", "equipment_recipe",
                      "equipment_profile_sha256", "schedule_recipe",
                      "schedule_profile_sha256", "equipment_scenario"):
            declared = {r.get(field) for r in members}
            declared.discard(None)
            if len(declared) > 1:
                raise ValueError(
                    f"event_union members of {m0['task_id']}/"
                    f"{m0['household_id']} disagree on {field}: "
                    f"{sorted(declared)}")
            if declared:
                row[field] = m0[field]
        row["window"] = "event_union"
        total_s = sum((durations or {}).get(r["window"], 0.0)
                      for r in members)
        def _val(v):
            return 0.0 if v in (None, "", "None") else float(v)
        for arm in ("no_dr", "dr"):
            for key in sum_keys:
                vals = [r.get(f"{arm}_{key}") for r in members]
                row[f"{arm}_{key}"] = (None if any(v in (None, "", "None")
                                                   for v in vals)
                                       else sum(_val(v) for v in vals))
            for key in extremum_keys:
                vals = [r.get(f"{arm}_{key}") for r in members]
                if any(v in (None, "", "None") for v in vals):
                    row[f"{arm}_{key}"] = None
                elif key in _UNION_MIN_KEYS:
                    row[f"{arm}_{key}"] = min(_val(v) for v in vals)
                else:
                    row[f"{arm}_{key}"] = max(_val(v) for v in vals)
            if total_s > 0 and any(f"{arm}_mean_temperature_C" in r
                                   for r in members):
                num = sum(_val(r.get(f"{arm}_mean_temperature_C"))
                          * (durations or {}).get(r["window"], 0.0)
                          for r in members)
                row[f"{arm}_mean_temperature_C"] = num / total_s
            for stat, pick in (("window_start_temperature_C",
                                lambda ms: ms[0]),
                               ("window_end_temperature_C",
                                lambda ms: ms[-1])):
                key = f"{arm}_{stat}"
                value = pick(members).get(key)
                if value not in (None, "", "None"):
                    row[key] = float(value)
            # Availability propagates: any unavailable member window makes
            # the union unavailable with the collected reasons.
            # A missing availability column means the run predates the
            # contract — infer availability from the metered total; an
            # explicit False always propagates.
            def _member_available(r):
                flag = r.get(f"{arm}_hvac_final_available")
                if flag in (None, ""):
                    return (r.get(f"{arm}_hvac_final_kWh")
                            not in (None, "", "None"))
                return str(flag).strip().lower() in ("true", "1", "yes")
            row[f"{arm}_hvac_final_available"] = all(
                _member_available(r) for r in members)
            reasons = sorted({str(
                r.get(f"{arm}_hvac_final_unavailable_reason"))
                for r in members
                if r.get(f"{arm}_hvac_final_unavailable_reason")
                not in (None, "", "None")})
            row[f"{arm}_hvac_final_unavailable_reason"] = (
                ";".join(reasons) or None)
        row["hvac_final_available"] = row["dr_hvac_final_available"]
        row["hvac_final_unavailable_reason"] = row[
            "dr_hvac_final_unavailable_reason"]
        for key in sum_keys + extremum_keys + ["mean_temperature_C"]:
            a, b = row.get(f"no_dr_{key}"), row.get(f"dr_{key}")
            row[f"delta_{key}"] = (None if a in (None, "", "None")
                                          or b in (None, "", "None")
                                   else float(b) - float(a))
        out.append(row)
    return out


def read_csv(path):
    path = Path(path)
    if not path.exists():
        return []
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def numeric(row, key, default=0.):
    value = row.get(key)
    return default if value in (None, "", "None") else float(value)


def _val(v):
    return 0.0 if v in (None, "", "None") else float(v)


def distribution(values):
    values = np.asarray(values, dtype=float)
    if not len(values):
        return {"n": 0}
    if not np.all(np.isfinite(values)):
        raise ValueError("nonfinite value in study result")
    return {"n": len(values), "mean": float(np.mean(values)), "sum": float(np.sum(values)),
        "min": float(np.min(values)), "q05": float(np.quantile(values, .05)),
        "q25": float(np.quantile(values, .25)), "median": float(np.median(values)),
        "q75": float(np.quantile(values, .75)), "q95": float(np.quantile(values, .95)),
        "max": float(np.max(values)), "std": float(np.std(values))}


def load_completed(matrix_path):
    matrix_path = Path(matrix_path)
    matrix = json.loads(matrix_path.read_text())
    tasks, results, rows, statuses = {}, {}, [], {}
    for task in matrix["tasks"]:
        tid = task["task_id"]
        result_path = Path(task["output_dir"]) / "pair_result.json"
        result = json.loads(result_path.read_text()) if result_path.exists() else {}
        statuses[tid] = result.get("status", "not_started")
        if statuses[tid] != "completed":
            continue
        if result.get("task_sha256") != task["task_sha256"]:
            raise ValueError(f"completed task fingerprint differs: {tid}")
        tasks[tid], results[tid] = task, result
        task_rows = read_csv(result["pair_metrics"])
        # Legacy v1 metrics lack the explicit known/available fields:
        # every recorded final energy was implicitly accountable, so the
        # known equivalent is the recorded total.
        if task_rows and "no_dr_hvac_final_known_kWh" not in task_rows[0]:
            for r in task_rows:
                for arm in ("no_dr", "dr"):
                    r[f"{arm}_hvac_final_known_kWh"] = r.get(
                        f"{arm}_hvac_final_kWh", "0") or "0"
                    # Availability was not declared in v1 rows: infer it
                    # from the recorded total so legacy nulls still mark
                    # the household unaccountable rather than "known".
                    r[f"{arm}_hvac_final_available"] = (
                        "True" if r.get(f"{arm}_hvac_final_kWh")
                        not in (None, "", "None") else "False")
                    r[f"{arm}_hvac_final_unavailable_reason"] = ""
                a, b = (r.get(f"{arm}_hvac_final_kWh")
                        for arm in ("no_dr", "dr"))
                r["delta_hvac_final_known_kWh"] = (
                    "" if a in (None, "", "None") or b in (None, "", "None")
                    else float(b) - float(a))
        if any(r["task_id"] != tid for r in task_rows):
            raise ValueError(f"metrics task identity differs: {tid}")
        expected={(str(hid),window) for hid in task["household_ids"] for window in task["windows"]}
        if {(r["household_id"],r["window"]) for r in task_rows} != expected:
            raise ValueError(f"metrics household/window coverage differs: {tid}")
        # hvac_final_kWh may be legitimately null for households whose
        # resolved carrier is not accountable; every other metric must be
        # present and non-empty. Columns wholly absent from the CSV
        # (written by an older metrics version) are tolerated but
        # recorded; present-but-empty cells always fail.
        # Unresolved carriers null out the whole measured-final-energy
        # family: totals, per-known-carrier columns and the electric peak.
        # A null is only legitimate where the matching arm's availability
        # flag is false (or, for deltas, either arm); elsewhere an empty
        # numeric cell remains a hard failure.
        nullable = ({"hvac_final_kWh", "hvac_final_known_kWh",
                     "peak_hvac_electric_kW"}
                    | {f"hvac_{c}_kWh"
                       for c in ("electricity", "gas", "oil", "district",
                                 "biomass")})
        base_required = {f"{arm}_{key}" for arm in ("no_dr","dr","delta")
                         for key in NUMERIC_METRICS if key not in nullable}
        if task_rows:
            # Only columns introduced after the original pair contract
            # may be wholly absent on legacy CSVs; a missing core column
            # (e.g. dr_thermal_kWh) is always a failure.
            optional = {f"{arm}_{key}" for arm in ("no_dr", "dr", "delta")
                        for key in ("min_temperature_C",
                                    "max_temperature_C", "peak_heat_kW",
                                    "peak_hvac_electric_kW", "occupied_h",
                                    "storage_delta_kWh")}
            absent = {k for k in base_required & optional
                      if k not in task_rows[0]}
            if absent:
                matrix.setdefault("_reader_missing_columns", {})[
                    tid] = sorted(absent)
                base_required -= absent
        def _unavailable(r, arm):
            return r.get(f"{arm}_hvac_final_available") in (False, "False")
        for r in task_rows:
            required = set(base_required)
            for arm in ("no_dr", "dr"):
                if _unavailable(r, arm):
                    required -= {f"{arm}_{k}" for k in nullable}
            if (_unavailable(r, "no_dr") or _unavailable(r, "dr")):
                required -= {f"delta_{k}" for k in nullable}
            if (not required.issubset(r)
                    or any(r[k] in (None, "") for k in required)):
                raise ValueError(f"missing numerical metric fields: {tid}")
        rows.extend(task_rows)
    # Synthesize union rows over event windows for repeated-event
    # schedules; legacy single-event studies keep their contiguous
    # 'event' window only.
    event_members = [w for w in (matrix.get("windows") or {})
                     if w != "event" and is_event_window(w)]
    if len(event_members) > 1:
        durations = {w: float(e - s)
                     for w, (s, e) in (matrix.get("windows") or {}).items()}
        rows.extend(_union_pair_rows(rows, event_members, durations))
    if not results:
        raise ValueError("no completed pairs are available for analysis")
    unique = {(r["task_id"], r["household_id"], r["window"]) for r in rows}
    if len(unique) != len(rows):
        raise ValueError("duplicate household/window pair rows")
    return matrix, tasks, results, rows, statuses


def summarize(matrix, tasks, results, rows, statuses, carriers):
    specs = scenario_specs(matrix)
    grouped = defaultdict(list)
    for row in rows:
        grouped[scenario_key(row), row["window"]].append(row)
    modes = {}
    for mode in ordered_scenarios(matrix, rows):
        spec = specs.get(mode) or {"mode": _PROP if mode.startswith(_PROP) else mode}
        output = {"windows": {}, "carriers": {},
                  "scenario": spec, "label": scenario_label(spec, spec.get("mode", mode))}
        for window in analysis_windows(matrix):
            subset = grouped[mode, window]
            output["windows"][window] = {}
            for key in NUMERIC_METRICS:
                stats = {}
                for arm in ("no_dr", "dr", "delta"):
                    values = [r.get(f"{arm}_{key}") for r in subset]
                    present = [v for v in values if v not in (None, "", "None")]
                    if len(present) != len(values):
                        # null final-energy rows: distribution over the
                        # known subset plus an explicit denominator
                        stats[arm] = distribution([_val(v) for v in present])
                        stats[arm]["n_total"] = len(values)
                        stats[arm]["n_unavailable"] = len(values) - len(present)
                    else:
                        stats[arm] = distribution([_val(v) for v in values])
                output["windows"][window][key] = stats
            # Separate stochastic-repeat variation of the selected-cohort mean
            # from variation of each household's mean effect across repeats.
            # The same nullable contract as the main distributions applies:
            # an identity contributes its mean over KNOWN paired deltas —
            # a null is never a fabricated zero change — and identities
            # with no accountable delta are reported in the denominator,
            # not averaged in as 0.
            for key in ("thermal_kWh","hvac_final_known_kWh","hvac_electricity_kWh","occupied_degree_hours"):
                for grouping,label in (("replicate_id","between_replicate_mean_delta"),
                                       ("household_id","between_household_mean_delta")):
                    identities = sorted({r[grouping] for r in subset})
                    means=[]
                    for identity in identities:
                        present = [r[f"delta_{key}"] for r in subset
                                   if r[grouping] == identity
                                   and r.get(f"delta_{key}")
                                   not in (None, "", "None")]
                        if present:
                            means.append(float(np.mean(
                                [float(v) for v in present])))
                    dist = distribution(means)
                    dist["n_total_identities"] = len(identities)
                    dist["n_unavailable_identities"] = (
                        len(identities) - len(means))
                    output["windows"][window][key][label]=dist
        evaluation = grouped[mode, "evaluation"]
        output["households"] = len({r["household_id"] for r in evaluation})
        output["replicates"] = len({r["replicate_id"] for r in evaluation})
        output["household_replicate_pairs"] = len(evaluation)
        # Households whose resolved carrier is not accountable report
        # null final energy. Energy direction claims use the known
        # subset only, and the denominator is reported explicitly.
        known = [r for r in evaluation
                 if str(r.get("dr_hvac_final_available")) in
                 ("True", "true", "1")]
        known_ids = {r["household_id"] for r in known}
        all_ids = {r["household_id"] for r in evaluation}
        output["final_energy_coverage"] = {
            "known_households": len(known_ids),
            "total_households": len(all_ids),
            "known_pairs": len(known),
            "total_pairs": len(evaluation),
            "unknown_household_ids": sorted(all_ids - known_ids),
        }
        output["adverse_outcomes"] = {
            "energy_denominator_pairs": len(known),
            "higher_total_final_energy_pairs": sum(numeric(r, "delta_hvac_final_kWh") > 1e-8 for r in known),
            "higher_occupied_discomfort_pairs": sum(numeric(r, "delta_occupied_degree_hours") > 1e-8 for r in evaluation),
            "lower_energy_and_higher_discomfort_pairs": sum(
                numeric(r, "delta_hvac_final_kWh") < -1e-8 and numeric(r, "delta_occupied_degree_hours") > 1e-8
                for r in known),
            "unchanged_energy_pairs": sum(abs(numeric(r, "delta_hvac_final_kWh")) <= 1e-8 for r in known),
        }
        # Group by the carrier that ACTUALLY took effect for the task
        # (equipment_profile + the task's equipment_scenario), not the
        # observed survey label: counterfactual runs must compare like-
        # for-like final-energy channels. The observed resolved label is
        # preserved separately below.
        def _eff(r):
            if callable(carriers):
                return carriers(r)
            return carriers.get(r["household_id"], "unknown")
        labels = sorted({_eff(r) for r in evaluation})
        for carrier in labels:
            subset = [r for r in evaluation if _eff(r) == carrier]
            known = [r for r in subset if r["delta_hvac_final_kWh"]
                     not in (None, "", "None")]
            output["carriers"][carrier] = {
                "households": len({r["household_id"] for r in subset}), "pairs": len(subset),
                "absolute_final_kWh": {arm: distribution([numeric(r, f"{arm}_hvac_final_kWh") for r in known]) for arm in ("no_dr", "dr")},
                "delta_final_kWh": distribution([numeric(r, "delta_hvac_final_kWh") for r in known]),
                "delta_electricity_kWh": distribution([numeric(r, "delta_hvac_electricity_kWh") for r in known]),
            }
        counts = {key: int(sum(numeric(r, key) for r in evaluation)) for key in
            ("dr_accepted", "dr_declined", "dr_withdrawn", "dr_apply_executed",
             "dr_apply_rejected", "restore_executed", "restore_rejected")}
        offered, published, zero_offer = 0, 0, 0
        control_states, restore_states = Counter(), Counter()
        endpoints = []
        for tid, task in tasks.items():
            if task_scenario(task) != mode:
                continue
            config = yaml.safe_load(Path(task["with_dr_config"]).read_text())
            for event in config["closed_loop"]["dr_events"]:
                published += sum(event.get("person_id") in (None, p["person_id"])
                                 for p in config["scenario"]["persons"])
            checkpoint = json.loads((Path(results[tid]["attempt_dir"]) / "with_dr/checkpoint.json").read_text())
            parts = checkpoint.get("dr_sessions", {}).get("parts", {}).values()
            for part in parts:
                offered += 1
                zero_offer += part.get("control_state") == "zero_offer"
                control_states[str(part.get("control_state"))] += 1
                restore_states[str(part.get("restore_state"))] += 1
            path = Path(task["output_dir"]) / "recovery_endpoints.json"
            endpoints.extend(json.loads(path.read_text()) if path.exists() else [])
        output["participation"] = {**counts, "published_person_events": published,
            "actually_offered_person_events": offered,
            "accepted_fraction_of_offered": counts["dr_accepted"]/offered if offered else None,
            "withdrawn_fraction_of_accepted": counts["dr_withdrawn"]/counts["dr_accepted"] if counts["dr_accepted"] else None,
            "undecided_person_events": offered-counts["dr_accepted"]-counts["dr_declined"],
            "zero_magnitude_acceptances": int(zero_offer),
            "final_control_states": dict(control_states), "final_restore_states": dict(restore_states)}
        output["recovery"] = {"endpoints": len(endpoints),
            "censored_at_0_1C_pairs": sum(bool(e.get("recovery_censored")) for e in endpoints),
            "end_delta_temperature_C": distribution([e["delta_temperature_C"] for e in endpoints]),
            "residual_storage_kWh": distribution([e["residual_storage_kWh"] for e in endpoints])}
        modes[mode] = output
    return {"version": "paired_study_analysis_v2",
        "scenarios": {mode: {"spec": specs.get(mode), "label": modes[mode]["label"]}
                      for mode in modes},
        "complete": all(v == "completed" for v in statuses.values()),
        "task_statuses": statuses, "sample_design": matrix["sample_design"],
        "profiles": {k: matrix.get(k) for k in
                     ("thermal_recipe", "thermal_realization_ids",
                      "thermal_profile_sha256", "equipment_recipe",
                      "equipment_scenarios", "equipment_profile_sha256",
                      "schedule_recipe", "schedule_profile_sha256")
                     if matrix.get(k) is not None},
        "thermal_uncertainty": ("multiple physical realizations: group by "
            "thermal_realization_id before pooling" if len(
            matrix.get("thermal_realization_ids") or []) > 1 else None),
        "windows_s": matrix["windows"],
        "evaluation_days": matrix["evaluation_days"], "warmup_days_excluded": matrix["warmup_days"],
        "interpretation": {
            "differences": "delta = DR minus no DR; negative energy means lower energy; positive degree-hours means more discomfort",
            "uncertainty": "Descriptive selected-household and conditional stochastic-repeat distributions; no population confidence interval",
            "variation_levels": "Pair distributions combine household and replicate variation; between_replicate_mean_delta varies the selected-cohort mean over repeats; between_household_mean_delta varies household means across the sample",
            "activity": "One day of colleague-provided parameterized stochastic occupancy/appliance trajectories, tiled across days; not measured activities",
            "weather": "Lausanne EPW typical meteorological year on a declared calendar; not observed 2025 weather",
            "energy": "thermal_kWh is delivered heat; final carrier energy uses declared device priors; grid reduction uses electricity channel only",
            "unknown": "unknown/other carrier energy remains separate and is never assigned to electricity",
            "comfort": "Occupied cumulative comfort endpoint difference; degree-hours and duration use actual dt; warmup excluded",
            "participation": "One representative per household; protocol decisions deduplicated by person/event; companions counted by executed request; zero magnitude separate",
            "recovery": "Remaining state difference at the observation endpoint is recorded; the full-window difference may include unrecovered stored heat",
        }, "modes": modes,
        "cost": {"summed_pair_wall_s": sum(r["elapsed_wall_s"] for r in results.values()),
            "household_steps": sum(r["household_steps"] for r in results.values()),
            "retained_bytes": sum(r["retained_bytes"] for r in results.values()),
            "raw_trace_bytes_processed": sum(r["raw_trace_bytes"] for r in results.values())}}


def configure_plots():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10,
        "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
        "grid.alpha": .18, "axes.titleweight": "bold", "figure.facecolor": "white",
        "savefig.facecolor": "white", "pdf.fonttype": 42})
    return plt


def save_figure(fig, directory, name):
    for suffix in ("png", "pdf"):
        fig.savefig(directory / f"{name}.{suffix}", dpi=160, bbox_inches="tight")


def plot_household(matrix, tasks, results, rows, out, plt):
    evaluation = sorted((r for r in rows if r["window"] == "evaluation"),
                        key=lambda r: (r["replicate_id"], int(r["household_id"]), r["task_id"]))
    specs = scenario_specs(matrix)
    # The mechanism example prefers the LOW-feedback proportional
    # terminals (alpha = 0 first, then 0.25): they show the DR mechanism
    # most clearly because the resident's setting dominates the valve
    # response. Higher-alpha or non-proportional scenarios only fill in
    # when no low-alpha candidate exists.
    def _alpha_of(row):
        spec = specs.get(scenario_key(row)) or {}
        if spec.get("mode") != _PROP:
            return None
        return spec.get("room_feedback_alpha")
    def _pref_rank(row):
        a = _alpha_of(row)
        return {0.0: 0, 0.25: 1}.get(a, 2 if a is not None else 3)
    best_rank = min((_pref_rank(r) for r in evaluation), default=3)
    preferred = [r for r in evaluation if _pref_rank(r) == best_rank]
    candidates = preferred or [r for r in evaluation if r["mode"] == _PROP] or evaluation
    accepted = [r for r in candidates if numeric(r, "dr_apply_executed") > 0]
    feedback_cases = [r for r in accepted if numeric(r, "dr_ordinary_applied") > 0]
    selected = (feedback_cases or accepted or candidates)[0]
    sel_alpha = _alpha_of(selected)
    selection_rule = (
        f"preferred_low_alpha({sel_alpha})_proportional_executed_dr_and_resident_adjustment_stable_replicate_household_order"
        if preferred and feedback_cases else
        f"preferred_low_alpha({sel_alpha})_proportional_executed_dr_stable_replicate_household_order"
        if preferred and accepted else
        f"preferred_low_alpha({sel_alpha})_proportional_no_executed_dr_available"
        if preferred else "available_scenario_executed_dr_and_feedback_then_stable_order")
    tid, hid = selected["task_id"], selected["household_id"]
    task, result = tasks[tid], results[tid]
    selected_config = yaml.safe_load(Path(task["with_dr_config"]).read_text())
    components = selected_config["closed_loop"]["household_overrides"][hid]["carriers"]
    carrier_label = "+".join(c["carrier"] for c in components)
    event_windows = [w for w in matrix["windows"] if is_event_window(w)]
    start = min(matrix["windows"][w][0] for w in event_windows)
    end = max(matrix["windows"][w][1] for w in event_windows)
    series = {arm: [r for r in read_csv(Path(result["attempt_dir"])/arm/"timeseries.csv.gz")
                    if r["household_id"] == hid] for arm in ("no_dr", "with_dr")}
    events = [r for r in read_csv(Path(result["attempt_dir"])/"with_dr/events.csv") if r["household_id"] == hid]
    fig, axes = plt.subplots(4, 1, figsize=(11.8, 10.2), sharex=True,
                             gridspec_kw={"height_ratios": [2.1, 1.5, 2, 1.6]})
    sel_label = scenario_label(specs.get(scenario_key(selected)) or {"mode": selected["mode"]},
                             selected["mode"])
    fig.suptitle(f"{sel_label}: DR and resident comfort feedback\nMechanism example · household {hid} · {selected['replicate_id']} · {carrier_label}",
                 fontsize=15, x=.07, ha="left", y=.995)
    # Full-run overview: every event and the whole recovery/tail period
    # stay inside the x-limits (no clipping of later events or the
    # post-event observation tail). A second zoomed figure focuses on the
    # first event neighbourhood.
    lo = (matrix["windows"]["evaluation"][0]-start)/3600 - .5
    hi = (matrix["windows"]["evaluation"][1]-start)/3600 + .5
    zoom_lo = max(lo, -6.)
    zoom_hi = min(hi, 26.)
    for arm, color, label in (("no_dr", BLUE, "No DR"), ("with_dr", RED, "DR")):
        data = series[arm]
        x = np.array([numeric(r, "interval_end_s")-start for r in data])/3600
        axes[0].plot(x, [numeric(r, "temperature_C") for r in data], color=color, label=label, lw=1.9)
        axes[1].step(x, [numeric(r, "target_C") for r in data], where="pre", color=color, label=f"{label}: applied", lw=1.6)
        if arm == "with_dr":
            req = [r for r in data if r.get("requested_target_C") not in (None, "", "None")]
            axes[1].scatter([(numeric(r,"elapsed_s")-start)/3600 for r in req],
                [numeric(r,"requested_target_C") for r in req], marker="x", color="black", s=30, zorder=4, label="DR: requested")
        axes[2].step(x, [numeric(r,"heat_kW") for r in data], where="pre", color=color, lw=1.6, label=f"{label}: heat")
        # Unmetered electricity stays empty on the household figure — a
        # known non-electric system still shows its real zero.
        axes[2].step(x, [(float(r["hvac_electric_kW"])
                          if r.get("hvac_electric_kW")
                          not in (None, "", "None") else float("nan"))
                         for r in data],
                     where="pre", color=color, lw=1.2, ls="--", label=f"{label}: electricity")
    data = series["with_dr"]
    x = np.array([numeric(r,"interval_end_s")-start for r in data])/3600
    axes[0].fill_between(x, [numeric(r,"comfort_low_C") for r in data], [numeric(r,"comfort_high_C") for r in data],
                         color="#d7e8d5", alpha=.45, zorder=0, label="Fixed comfort band")
    axes[0].set_ylabel("Room temperature (°C)")
    axes[1].set_ylabel("Room target (°C)")
    axes[2].set_ylabel("Heat / electric power (kW)")
    occupied = [numeric(r,"occupied")*.55 for r in data]
    axes[3].fill_between(x, 0, occupied, step="pre", color="#78986f", alpha=.45, label="At home")
    limited = [numeric(r,"capacity_limited")*.25+.7 for r in data]
    axes[3].fill_between(x, .7, limited, step="pre", color="#daa646", alpha=.7, label="Capacity limit")
    labels = set()
    for event in events:
        action, reason = event["action"], event["reason"]
        if action == "request_local_setpoint":
            label = {"dr_participation": "DR control", "dr_revoke": "Restore",
                     "dr_reduce_discomfort": "DR comfort relief"}.get(reason, "Daily comfort adjustment")
        else:
            label = {"accept_dr": "Accept", "decline_dr": "Decline", "withdraw_dr": "Withdraw"}.get(action, action)
        is_physical = action == "request_local_setpoint"
        marker = "o" if is_physical else "v"
        successful = (event.get("executed") == "True" if is_physical
                      else event["status"] == "accepted")
        color = (RED if label in ("DR control", "Accept") else BLUE if label == "Restore"
                 else "#9474ab" if label == "DR comfort relief" else GREY)
        t = (numeric(event,"elapsed_s")-start)/3600
        axes[3].scatter([t], [1.35 if is_physical else 1.9], marker=marker, s=44,
            facecolors=color if successful else "none", edgecolors=color, label=label if label not in labels else None, zorder=5)
        labels.add(label)
    axes[3].set_yticks([.25,.85,1.35,1.9], ["At home", "Limited", "Device", "Decision"])
    axes[3].set_ylim(-.1,2.2)
    n_ev = len(event_windows)
    axes[3].set_xlabel(
        f"Hours from first DR event (shaded: {n_ev} event"
        f"{'s' if n_ev != 1 else ''} spanning "
        f"{(end-start)/3600:g} h)")
    for ax in axes:
        for w in event_windows:
            ws,we = matrix["windows"][w]
            ax.axvspan((ws-start)/3600,(we-start)/3600,color="#ead9be",alpha=.35,zorder=-1)
        ax.set_xlim(lo,hi)
        ax.legend(loc="upper right", fontsize=8, ncol=3)
    selection_caption = (f"Selection: preferred low-alpha (α = {sel_alpha:g}) proportional-WCC scenario; executed DR with resident adjustment where available."
                         if preferred and sel_alpha is not None else
                         "Selection: available scenario; executed DR with resident adjustment where available.")
    fig.text(.07,.008,selection_caption+"\nStable replicate/household order; illustrates DR and resident actions. Comfort band stays fixed.\nSolid power = delivered heat; dashed power = final HVAC electricity. Filled actions succeeded; hollow actions were rejected.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.02,.065,1,.94])
    save_figure(fig,out,"01_household_event")
    if zoom_hi - zoom_lo < hi - lo - 1.:
        # Local zoom around the first events; the full-run figure above
        # always keeps every event and the final recovery visible.
        for ax in axes:
            ax.set_xlim(zoom_lo, zoom_hi)
        save_figure(fig,out,"01b_household_event_first_events_zoom")
    plt.close(fig)
    return {"task_id": tid, "household_id": hid, "mode": selected["mode"],
            "scenario_id": scenario_key(selected),
            "replicate_id": selected["replicate_id"], "selection_rule": selection_rule,
            "example_purpose": "illustrate shared DR execution, resident comfort feedback and recovery ownership",
            "paired_full_window": selected}


def aggregate_series(tasks, results):
    """Per-timestamp cohort means. ``heat_kW`` is accountable for every
    household; ``hvac_electric_kW`` is the mean over the KNOWN subset —
    a household whose electricity is unmetered must not collapse into a
    fabricated zero — with the known/total coverage recorded beside it
    (None when no household is accountable at that timestamp)."""
    collected = defaultdict(lambda: defaultdict(list))
    expected_counts=Counter()
    for tid, task in tasks.items():
        expected_counts[task_scenario(task)]+=len(task["household_ids"])
        for arm in ("no_dr", "with_dr"):
            arm_rows=read_csv(Path(results[tid]["attempt_dir"])/arm/"timeseries.csv.gz")
            identities={(r["household_id"],r["elapsed_s"]) for r in arm_rows}
            if len(identities)!=len(arm_rows) or len(arm_rows)!=len(task["household_ids"])*results[tid][f"{arm}_steps"]:
                raise ValueError(f"compact series is not complete all-step evidence: {tid}/{arm}")
            for row in arm_rows:
                key = (int(numeric(row,"elapsed_s")),int(numeric(row,"interval_end_s")))
                electric = row.get("hvac_electric_kW")
                electric = (None if electric in (None, "", "None")
                            else float(electric))
                collected[task_scenario(task),arm][key].append(
                    (numeric(row,"heat_kW"), electric))
    for (mode,arm),values in collected.items():
        if any(len(v)!=expected_counts[mode] for v in values.values()):
            raise ValueError(f"inconsistent averaging coverage: {mode}/{arm}")
    aggregated = {}
    for key, vals in collected.items():
        per_t = {}
        for t, pairs in vals.items():
            heats = [p[0] for p in pairs]
            known_electric = [p[1] for p in pairs if p[1] is not None]
            per_t[t] = {
                "heat_kW": float(np.mean(heats)),
                "hvac_electric_kW": (float(np.mean(known_electric))
                                     if known_electric else None),
                "hvac_electric_known_n": len(known_electric),
                "n_households": len(pairs)}
        aggregated[key] = per_t
    return aggregated


def plot_reduction(matrix,tasks,results,rows,out,plt):
    specs = scenario_specs(matrix)
    modes = ordered_scenarios(matrix, rows)
    fig,axes = plt.subplots(3,len(modes),figsize=(max(7,4.4*len(modes)),10),squeeze=False)
    fig.suptitle("How much is reduced during DR, and how much returns afterward?",fontsize=16,x=.05,ha="left",y=.995)
    aggregate = aggregate_series(tasks,results)
    event_windows = [w for w in matrix["windows"] if is_event_window(w)]
    start = min(matrix["windows"][w][0] for w in event_windows)
    end = max(matrix["windows"][w][1] for w in event_windows)
    for column,mode in enumerate(modes):
        axes[0,column].set_title(scenario_label(specs.get(mode), mode),fontsize=11,pad=12)
        for arm,color,label in (("no_dr",BLUE,"No DR"),("with_dr",RED,"DR")):
            vals = aggregate[mode,arm]
            grid = sorted(vals)
            x = [(t[1]-start)/3600 for t in grid]
            # A null electricity mean is genuinely unaccountable at that
            # instant — the line stays empty there rather than dropping
            # to a fabricated zero.
            heat_y = [vals[t]["heat_kW"] for t in grid]
            electric_y = [(vals[t]["hvac_electric_kW"]
                           if vals[t]["hvac_electric_kW"] is not None
                           else float("nan")) for t in grid]
            axes[0,column].step(x, heat_y, where="pre", color=color,
                                lw=1.5, label=label)
            axes[1,column].step(x, electric_y, where="pre", color=color,
                                lw=1.5, label=label)
        # Report the electricity coverage alongside the mean — the known
        # subset can differ from the cohort size (e.g. gas boilers have
        # a real zero while unresolved equipment contributes nothing).
        coverages = {
            f'{aggregate[mode,arm][t]["hvac_electric_known_n"]}/'
            f'{aggregate[mode,arm][t]["n_households"]}'
            for arm in ("no_dr", "with_dr") for t in aggregate[mode,arm]}
        axes[1,column].text(
            .99, .02, f'electricity mean over {"/".join(sorted(coverages))}'
            ' accountable', transform=axes[1,column].transAxes,
            fontsize=8, color=GREY, ha="right", va="bottom")
        for k,label in ((0,"Heat (kW thermal / hh)"),(1,"HVAC electricity (kW / hh)")):
            ax=axes[k,column]
            for w in event_windows:
                ws,we = matrix["windows"][w]
                ax.axvspan((ws-start)/3600,(we-start)/3600,color="#ead9be",alpha=.55,zorder=0)
            ax.set_xlabel("Hours from first DR event start")
            ax.set_xlim((matrix["windows"]["evaluation"][0]-start)/3600,(matrix["windows"]["evaluation"][1]-start)/3600)
            ax.set_ylabel(label if column==0 else "")
            ax.legend(fontsize=8,loc="upper right")
        ax=axes[2,column]
        vals=[]
        # Event windows: the union row for repeated-event schedules or
        # the contiguous legacy 'event' window; post-event recovery is
        # whichever window follows the last event.
        event_row = "event_union" if "event_union" in {
            r["window"] for r in rows} else "event"
        recovery_row = ("post_recovery" if "post_recovery"
                        in matrix["windows"] else "recovery")
        eval_hours = (matrix["windows"]["evaluation"][1] -
                      matrix["windows"]["evaluation"][0]) / 3600
        for window,sign in ((event_row,-1),(recovery_row,1),("evaluation",-1)):
            subset=[r for r in rows if scenario_key(r)==mode and r["window"]==window]
            vals.append([sign*numeric(r,"delta_thermal_kWh") for r in subset])
        bp=ax.boxplot(vals,positions=[0,1,2],widths=.4,patch_artist=True,showfliers=False)
        for box,color in zip(bp["boxes"],["#c9aa73","#94b2cd","#9db694"]):
            box.set_facecolor(color)
        for i,values in enumerate(vals):
            jitter=np.linspace(-.13,.13,len(values)) if len(values)>1 else [0]
            ax.scatter(i+np.asarray(jitter),values,s=8,alpha=.35,color=GREY,zorder=2)
        ax.axhline(0,color=GREY,lw=.8)
        ax.set_xticks([0,1,2],["Event heat\nreduction","Post-event\nextra heat",f"{eval_hours:g} h heat\ndifference"])
        ax.set_ylabel("Paired heat (kWh thermal / hh)" if column==0 else "")
    for row_axes in axes:
        lower=min(ax.get_ylim()[0] for ax in row_axes)
        upper=max(ax.get_ylim()[1] for ax in row_axes)
        for ax in row_axes:
            ax.set_ylim(lower,upper)
    fig.text(.05,.01,"Top: unweighted means; heat averages over all households while HVAC electricity averages over the accountable subset only (coverage noted on each panel — a real zero for a known non-electric system is kept).\nBottom: dots are household × replicate pairs; boxes show median and quartiles. Positive reduction means less heat within that window.\nThe full-window difference includes changed targets and terminal stored heat. Positive post-event extra heat means more heat with DR. Shading marks DR.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.01,.075,1,.95])
    save_figure(fig,out,"02_reduction_and_recovery")
    plt.close(fig)


def plot_heterogeneity(matrix,rows,carriers,out,plt):
    specs = scenario_specs(matrix)
    modes=ordered_scenarios(matrix, rows)
    evaluation=[r for r in rows if r["window"]=="evaluation"]
    eval_hours=(matrix["windows"]["evaluation"][1]-matrix["windows"]["evaluation"][0])/3600
    fig,axes=plt.subplots(3,len(modes),figsize=(max(7,4.4*len(modes)),15),squeeze=False,
                          gridspec_kw={"height_ratios":[1.15,1.15,1]})
    fig.suptitle("Which households save energy, and which experience more discomfort?",fontsize=16,x=.05,ha="left",y=.995)
    all_carriers=set()
    for column,mode in enumerate(modes):
        subset=[r for r in evaluation if scenario_key(r)==mode]
        ids=sorted({r["household_id"] for r in subset},key=int)
        axes[0,column].set_title(scenario_label(specs.get(mode), mode),fontsize=11,pad=12)
        for y,hid in enumerate(ids):
            hrows=[r for r in subset if r["household_id"]==hid]
            no=np.mean([numeric(r,"no_dr_thermal_kWh") for r in hrows])
            dr=np.mean([numeric(r,"dr_thermal_kWh") for r in hrows])
            axes[0,column].plot([no,dr],[y,y],color=GREY,lw=1.2)
            axes[0,column].scatter([no],[y],color=BLUE,s=23,label="No DR" if y==0 else None)
            axes[0,column].scatter([dr],[y],color=RED,s=23,marker="x",label="DR" if y==0 else None)
            no_comfort=np.mean([numeric(r,"no_dr_occupied_degree_hours") for r in hrows])
            dr_comfort=np.mean([numeric(r,"dr_occupied_degree_hours") for r in hrows])
            axes[1,column].plot([no_comfort,dr_comfort],[y,y],color=GREY,lw=1.2)
            axes[1,column].scatter([no_comfort],[y],color=BLUE,s=23)
            axes[1,column].scatter([dr_comfort],[y],color=RED,s=23,marker="x")
            carrier=(carriers(hrows[0]) if callable(carriers)
                     else carriers.get(hid,"unknown"))
            all_carriers.add(carrier)
            color=CARRIER_COLORS.get(carrier, "#626a75")
            # Pairs with null final energy are not plotted at (0, q):
            # no-energy-claim rows stay visible in the window summary but
            # never pollute the energy-discomfort scatter.
            known=[r for r in hrows if r["delta_hvac_final_kWh"]
                   not in (None,"","None")]
            x=[numeric(r,"delta_hvac_final_kWh") for r in known]
            q=[numeric(r,"delta_occupied_degree_hours") for r in known]
            if x:
                axes[2,column].scatter(x,q,color=color,s=12,alpha=.25)
                axes[2,column].scatter([np.mean(x)],[np.mean(q)],color=color,s=42,
                                      edgecolors="white",linewidths=.7,zorder=3)
        axes[0,column].set_yticks(range(len(ids)),ids,fontsize=8)
        axes[0,column].set_ylabel("Household ID")
        axes[0,column].set_xlabel(f"Delivered heat over {eval_hours:g} h (kWh thermal)")
        axes[0,column].legend(fontsize=8)
        axes[1,column].set_yticks(range(len(ids)),ids,fontsize=8)
        axes[1,column].set_ylabel("Household ID")
        axes[1,column].set_xlabel(f"Occupied discomfort over {eval_hours:g} h (K·h)")
        axes[2,column].axhline(0,color=GREY,lw=.8)
        axes[2,column].axvline(0,color=GREY,lw=.8)
        axes[2,column].set_xlabel("DR − no DR final HVAC energy (kWh)\n← lower energy | higher energy →")
        axes[2,column].set_ylabel("DR − no DR occupied discomfort (K·h)\n↑ more discomfort")
    for row_axes in axes:
        lower=min(ax.get_xlim()[0] for ax in row_axes)
        upper=max(ax.get_xlim()[1] for ax in row_axes)
        for ax in row_axes:
            ax.set_xlim(lower,upper)
    lower=min(ax.get_ylim()[0] for ax in axes[2])
    upper=max(ax.get_ylim()[1] for ax in axes[2])
    for ax in axes[2]:
        ax.set_ylim(lower,upper)
    handles=[plt.Line2D([0],[0],marker="o",color="none",
                        markerfacecolor=CARRIER_COLORS.get(c, "#626a75"),
                        label=c)
             for c in sorted(all_carriers)]
    fig.legend(handles=handles,loc="lower center",ncol=min(7,len(handles)),bbox_to_anchor=(.5,.047),frameon=False)
    fig.text(.05,.01,"Top two rows: absolute household means across repeats; blue dots = no DR, red crosses = DR. Bottom: pale dots = repeats; larger dots = household means.\nCarrier colors distinguish final-energy channels, including unknown. Occupied discomfort combines cold and hot degree-hours; the summary retains both separately.",fontsize=9,color=GREY)
    fig.tight_layout(rect=[.01,.09,1,.95])
    save_figure(fig,out,"03_household_energy_comfort")
    plt.close(fig)


def _proportional_terminal_params(matrix, tasks):
    """Distinct (alpha, T_ref, band, offset) tuples of proportional scenarios,
    read from frozen scenario specs or, for legacy matrices, the frozen
    household_overrides of the first completed task config."""
    specs = scenario_specs(matrix)
    found = {}
    for sid, spec in specs.items():
        if spec.get("room_feedback_alpha") is not None:
            found[sid] = (
                spec["room_feedback_alpha"],
                spec.get("feedback_reference_C", 20.0),
                spec.get("proportional_band_K", 2.0),
                spec.get("close_offset_K", 0.0),
            )
    if found:
        return found
    # legacy fallback: read the frozen YAML terminal block
    for tid, task in tasks.items():
        if task["mode"] != _PROP:
            continue
        config = yaml.safe_load(Path(task["with_dr_config"]).read_text())
        overrides = config["closed_loop"].get("household_overrides") or {}
        terminal = (next(iter(overrides.values()), {}) or {}).get("terminal") or {}
        found[task_scenario(task)] = (
            terminal.get("room_feedback_alpha", 1.0),
            terminal.get("feedback_reference_C", 20.0),
            terminal.get("proportional_band_K", 2.0),
            terminal.get("close_offset_K", 0.0),
        )
    return found


def plot_room_feedback(matrix, tasks, out, plt):
    """Two-view mechanism figure: u(T_room) at fixed setting and u(s) at
    fixed room temperature, drawn from the frozen terminal parameters."""
    params = _proportional_terminal_params(matrix, tasks)
    if not params:
        return None
    specs = scenario_specs(matrix)
    setting_fixed = 20.0
    room_fixed = 21.0
    fig, axes = plt.subplots(1, 2, figsize=(11.8, 4.9))
    table_rows = []
    for sid, (alpha, tref, band, offset) in sorted(
            params.items(), key=lambda kv: kv[1][0]):
        color = scenario_color(specs.get(sid), _PROP)
        label = f"alpha = {alpha:g}"
        # Panel A: fixed local setting, room temperature varies
        t_room = np.linspace(14.0, 26.0, 481)
        u_a = np.clip((setting_fixed + offset - (tref + alpha * (t_room - tref))) / band, 0.0, 1.0)
        axes[0].plot(t_room, u_a, color=color, lw=2.0, label=label)
        # Panel B: fixed room temperature, local setting varies
        setting = np.linspace(17.0, 24.0, 281)
        u_b = np.clip((setting + offset - (tref + alpha * (room_fixed - tref))) / band, 0.0, 1.0)
        axes[1].plot(setting, u_b, color=color, lw=2.0, label=label)
        for x, u in zip(t_room, u_a):
            table_rows.append(dict(panel="A_fixed_setting_20C", alpha=alpha,
                t_ref_C=tref, band_K=band, offset_K=offset,
                x_label="room_temperature_C", x=float(x), u=float(u)))
        for x, u in zip(setting, u_b):
            table_rows.append(dict(panel="B_fixed_room_21C", alpha=alpha,
                t_ref_C=tref, band_K=band, offset_K=offset,
                x_label="local_setting_C", x=float(x), u=float(u)))
    any_spec = next(iter(params.values()))
    _, tref, band, offset = any_spec
    for ax in axes:
        ax.axvline(tref, color=GREY, lw=0.9, ls=":", zorder=0)
    axes[0].annotate(f"T_ref = {tref:g}°C", (tref, 1.02), fontsize=8, color=GREY,
                     ha="center", annotation_clip=False)
    axes[1].annotate(f"T_ref = {tref:g}°C", (tref, 1.02), fontsize=8, color=GREY,
                     ha="center", annotation_clip=False)
    axes[0].set_title("Room feedback at a fixed setting (s = 20°C)", fontsize=12)
    axes[0].set_xlabel("Room temperature (°C)")
    axes[0].set_ylabel("Conducting ratio u (0–1)")
    axes[0].set_xlim(14, 26)
    axes[0].set_ylim(-0.03, 1.05)
    axes[0].legend(fontsize=9, loc="upper right")
    axes[1].set_title("Manual adjustment at a fixed room temperature (T_room = 21°C)", fontsize=12)
    axes[1].set_xlabel("Local setting s (°C)")
    axes[1].set_ylabel("Conducting ratio u (0–1)")
    axes[1].set_xlim(17, 24)
    axes[1].set_ylim(-0.03, 1.05)
    axes[1].legend(fontsize=9, loc="lower right")
    fig.suptitle("How does room feedback change the valve response?", fontsize=15, x=0.04, ha="left")
    fig.text(0.04, 0.012,
        f"T_eff = T_ref + alpha × (T_room − T_ref);  u = clip((s + {offset:g} K − T_eff) / {band:g} K, 0, 1). "
        "The setting stays at 20°C in the left panel; the room stays at 21°C in the right panel.",
        fontsize=9, color=GREY)
    fig.tight_layout(rect=[0.0, 0.06, 1.0, 0.93])
    save_figure(fig, out, "04_room_feedback")
    plt.close(fig)
    write_csv(out / "04_room_feedback_values.csv", table_rows)
    return {"figure": "04_room_feedback.png",
            "table": "04_room_feedback_values.csv",
            "alphas": sorted(p[0] for p in params.values()),
            "t_ref_C": tref, "band_K": band, "offset_K": offset,
            "setting_fixed_C": setting_fixed, "room_fixed_C": room_fixed}


def analyze(matrix_path,output_dir=None,plots=True):
    matrix_path=Path(matrix_path)
    out=Path(output_dir) if output_dir else matrix_path.parent/"analysis"
    out.mkdir(parents=True,exist_ok=True)
    matrix,tasks,results,rows,statuses=load_completed(matrix_path)
    # Carrier grouping uses the EFFECTIVE resolved carrier (post survey-
    # primary parsing and equipment scenario), not the stale raw-cohort
    # label; legacy manifests without the resolved column fall back to
    # their declared carrier.
    manifest = read_csv(matrix_path.parent/"cohort/cohort_manifest.csv")
    # Observed resolved carrier (survey/QB parse) — retained for
    # provenance but NOT used to group counterfactual results.
    observed={r["household_id"]:r.get("resolved_carrier") or r["carrier"]
              for r in manifest}
    techs={r["household_id"]:r.get("resolved_technology","")
           for r in manifest}
    statuses_map={r["household_id"]:r.get("resolved_status","")
                  for r in manifest}
    equipment_profile = json.loads(
        (matrix_path.parent/"equipment_profile.json").read_text()
    ) if (matrix_path.parent/"equipment_profile.json").exists() else {}
    eh = equipment_profile.get("households", {})
    equip_rows = ({str(k): v for k, v in eh.items()}
                  if isinstance(eh, dict)
                  else {r["household_id"]: r for r in eh})
    # Effective carrier label per metric row: the equipment_profile
    # resolution combined with the task's declared equipment_scenario.
    # A heat_pump_accounting run therefore groups households under the
    # electricity channel they were actually billed against, while
    # `observed` above still records the survey label.
    from .cohort import EngineeringPriors
    from .equipment import effective_carriers as _effective_carriers
    _priors = EngineeringPriors()
    _specs = scenario_specs(matrix)

    def _scenario_of_row(r):
        return (r.get("scenario_id")
                or (tasks.get(r["task_id"]) or {}).get("scenario_id")
                or r.get("mode"))

    def effective_label(r):
        spec = _specs.get(_scenario_of_row(r)) or {}
        eq_scen = spec.get("equipment_scenario") or "observed"
        res = equip_rows.get(str(r["household_id"]))
        if res is None:
            return observed.get(str(r["household_id"]), "unknown")
        comps = _effective_carriers(res, eq_scen, _priors)
        return "+".join(c.get("carrier") or "unknown" for c in comps) \
            or "unknown"

    # Persist the synthesized union rows so downstream consumers (the
    # report's representative-example story, external audits) read the
    # same identity/availability-checked aggregation instead of
    # re-deriving it from member windows.
    union_rows = [r for r in rows if r["window"] == "event_union"]
    if union_rows:
        write_csv(out / "paired_metrics_event_union.csv", union_rows)
    summary=summarize(matrix,tasks,results,rows,statuses,effective_label)
    summary["equipment_labels"] = {
        "grouping": "carriers[] groups pairs by the task-effective carrier "
                    "(equipment_profile + equipment_scenario)",
        "observed_resolved_carrier": observed,
        "observed_resolved_technology": techs,
        "observed_resolved_status": statuses_map,
    }
    if matrix.get("_reader_missing_columns"):
        summary["reader_notes"] = {
            "legacy_missing_pair_columns":
                matrix["_reader_missing_columns"]}
    if plots:
        plt=configure_plots()
        summary["representative"]=plot_household(matrix,tasks,results,rows,out,plt)
        plot_reduction(matrix,tasks,results,rows,out,plt)
        plot_heterogeneity(matrix,rows,effective_label,out,plt)
        summary["room_feedback"]=plot_room_feedback(matrix,tasks,out,plt)
    (out/"summary.json").write_text(json.dumps(summary,indent=2,allow_nan=False),encoding="utf-8")
    print(json.dumps({"complete":summary["complete"],"completed_tasks":len(results),
                      "paired_metric_rows":len(rows),"analysis_dir":str(out)}))
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix",type=Path,required=True)
    parser.add_argument("--output-dir",type=Path)
    parser.add_argument("--no-plots",action="store_true")
    args=parser.parse_args(argv)
    analyze(args.matrix,args.output_dir,not args.no_plots)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
