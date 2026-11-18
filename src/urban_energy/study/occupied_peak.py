"""Analyse the three ventilation levels of the occupied evening peak study."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import Counter, defaultdict
from contextlib import ExitStack
from itertools import chain, groupby, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import yaml

from ..config import resolve_path
from .equipment import load_survey_rows, survey_by_household
from .experiment import _resolve_task, _verify_task_profiles, save_json, sha256
from .metrics import KNOWN_CARRIERS
from .normalization import COMFORT, normalize_option, verify_bound_crosswalk
from .schedule import dr_event_list, load_schedule_profile

from .ventilation import VENTILATION_ACH as LEVELS
from .ventilation import load_profile, scenario_metadata, verify_matrix, verify_task
ARMS = {"no_dr": "no_dr", "with_dr": "dr"}
METRICS = (
    "occupied_cold_degree_hours", "occupied_h",
    "mean_temperature_C", "min_temperature_C", "max_temperature_C",
    "thermal_kWh", "hvac_final_kWh", "hvac_final_known_kWh",
    "non_hvac_kWh", *(f"hvac_{c}_kWh" for c in KNOWN_CARRIERS),
)
SUM_ON_UNION = {
    "occupied_cold_degree_hours", "occupied_h", "thermal_kWh",
    "hvac_final_kWh", "hvac_final_known_kWh", "non_hvac_kWh",
    *(f"hvac_{c}_kWh" for c in KNOWN_CARRIERS),
}
TRACE_METRICS = ("occupied_min_temperature_C", "occupied_mean_temperature_C")
COMPARE_METRICS = (*METRICS, *TRACE_METRICS)
RECOVERY_TOLERANCE_K = 0.1


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _indexed(rows, key, label, expected=None):
    out = {}
    for row in rows:
        identity = key(row)
        _require(identity not in out, f"{label}: duplicate {identity}")
        out[identity] = row
    if expected is not None:
        missing, unexpected = expected - out.keys(), out.keys() - expected
        _require(not (missing or unexpected),
                 f"{label}: missing {len(missing)}, unexpected {len(unexpected)}; "
                 f"examples {sorted(missing)[:2]} / {sorted(unexpected)[:2]}")
    return out


def _number(value):
    if value is None or value == "":
        return None
    result = float(value)
    _require(math.isfinite(result), f"non-finite measurement {value}")
    return result


def _difference(left, right):
    return None if left is None or right is None else left - right


def _files(hashes, base, verified):
    out = {}
    for spelling, digest in hashes.items():
        path = (base / spelling).resolve()
        if path not in verified:
            verified[path] = sha256(path)
        _require(verified[path] == digest, f"frozen input changed: {path}")
        out[path] = digest
    return out


def _same(values, label):
    ordinary, *others = values
    _require(all(value == ordinary for value in others), f"unmatched {label}")
    return ordinary


def _trial_key(task):
    return task["scenario_id"], task["replicate_id"], task["thermal_realization_id"]


def _survey(inputs, household_ids):
    survey_paths = [p for p in inputs if p.name == "data_survey_for_llm.csv"
                    and tuple(p.parts[-3:-1]) == ("raw", "households")]
    if not survey_paths:
        return {}, {"status": "no_frozen_raw_survey"}
    _require(len(survey_paths) == 1, "ambiguous source for the raw survey")
    root = survey_paths[0].parents[2]
    crosswalk_path = root / "derived" / "entity_crosswalk.csv"
    verify_path = root / "derived" / "entity_crosswalk_verify.json"
    _require(crosswalk_path in inputs and verify_path in inputs,
             "raw survey requires its frozen verified entity crosswalk")
    crosswalk, audit = verify_bound_crosswalk(root)
    crosswalk = _indexed(crosswalk, lambda row: row["household_id"], "survey")
    _require(set(household_ids) <= crosswalk.keys(), "survey lacks selected households")
    rows = survey_by_household(crosswalk, load_survey_rows(root))
    field = "comfort_winter"
    if not rows or field not in next(iter(rows.values())):
        return {}, {"status": "winter_field_absent", "overall_field": None}
    values = {
        hid: normalize_option(rows[hid][field], COMFORT, field)
        for hid in household_ids
    }
    return values, {
        "status": "winter_comfort_only", "source_field": field, "overall_field": None,
        "crosswalk_sha256": audit["crosswalk_sha256"],
        "use": "Descriptive winter survey category. No temperature or penalty is inferred.",
    }


def _config_comparison(task, configs, inputs):
    """Compare effective configuration while allowing relocated identical files."""
    normalized = {}
    for arm, cfg in configs.items():
        # Configs are used below to verify the ventilation profile and event list.
        cfg = json.loads(json.dumps(cfg))
        wiring = cfg["closed_loop"]
        wiring.pop("extra_ventilation", None)
        cfg.pop("outputs_dir", None)
        for section, field in ((wiring["source"], "path"),
                               (cfg["scenario"]["weather"], "epw_path")):
            path = resolve_path(section[field], Path(task[f"{arm}_config"]).parent,
                                Path(task["repo_root"])).resolve()
            _require(path in inputs, f"{arm}: source/weather file not in frozen inputs: {path}")
            section[field] = inputs[path]
        normalized[arm] = cfg
    no, dr = normalized.values()
    events = dr["closed_loop"].pop("dr_events")
    _require(no["closed_loop"].pop("dr_events") == [] and no == dr,
             "DR and no-DR configurations differ beyond the event list")
    return no, events


def _union_rows(indexed, windows, unions, household_ids):
    for window, parts in unions.items():
        duration = sum(windows[n][1] - windows[n][0] for n in parts)
        for hid in household_ids:
            members = [indexed[hid, n] for n in parts]
            joined = {}
            for field in METRICS:
                for prefix in ARMS.values():
                    key = f"{prefix}_{field}"
                    values = [member[key] for member in members]
                    if any(value is None for value in values):
                        joined[key] = None
                    elif field in SUM_ON_UNION:
                        joined[key] = math.fsum(values)
                    elif field == "min_temperature_C":
                        joined[key] = min(values)
                    elif field == "max_temperature_C":
                        joined[key] = max(values)
                    else:
                        joined[key] = math.fsum(
                            value * (windows[n][1] - windows[n][0])
                            for n, value in zip(parts, values)
                        ) / duration
            for prefix in ARMS.values():
                for meta in ("hvac_final_available", "hvac_final_unavailable_reason"):
                    key = f"{prefix}_{meta}"
                    joined[key] = _same([member[key] for member in members], f"{hid} {key}")
            indexed[hid, window] = joined


def _paired_metrics(task, windows, unions):
    task_dir = Path(task["output_dir"])
    result = _json(task_dir / "pair_result.json")
    _require(result["status"] == "completed" and result["task_sha256"] == task["task_sha256"]
             and result["task_id"] == task["task_id"] and result["shared_state_exact"] is True
             and result["scenario_id"] == task["scenario_id"]
             and result["replicate_id"] == task["replicate_id"]
             and result["household_ids"] == task["household_ids"]
             and result["ventilation_scenario"] == task["ventilation_scenario"]
             and result["ventilation_profile_sha256"] == task["ventilation_profile_sha256"],
             f"{task_dir}: result does not prove a completed matched pair")
    attempt = result["attempt"]
    _require(type(attempt) is int and attempt >= 1, f"{task_dir}: invalid attempt")
    run_dir = task_dir / f"attempt_{attempt:02d}"
    warm = run_dir / "warmup" / "checkpoint.json"
    _require(sha256(warm) == result["shared_checkpoint_sha256"],
             f"{task_dir}: warmup checkpoint differs from completed pair")
    # A relocated portable run can have a different weather path spelling.
    checkpoint = _json(warm)
    if checkpoint.get("weather"):
        checkpoint["weather"].pop("path", None)
    checkpoint.pop("extra_ventilation_sha256", None)
    household_ids = set(task["household_ids"])
    with (task_dir / "paired_metrics.csv").open(newline="", encoding="utf-8") as file:
        indexed = _indexed(
            csv.DictReader(file), lambda row: (row["household_id"], row["window"]),
            str(task_dir), {(hid, name) for hid in household_ids for name in windows},
        )
    _require(result["paired_rows"] == len(indexed), f"{task_dir}: paired row count changed")
    for (hid, name), row in indexed.items():
        for field in ("task_id", "scenario_id", "mode", "replicate_id",
                      "thermal_realization_id", "schedule_profile_sha256",
                      "thermal_profile_sha256", "equipment_profile_sha256", "ventilation_profile_sha256"):
            _require(row[field] == task[field], f"{task_dir}: paired row differs on {field}")
        _require(row["ventilation_scenario_id"] == task["ventilation_scenario"]["id"],
                 f"{task_dir}: paired row ventilation scenario differs from task")
        for prefix in ARMS.values():
            for metric in METRICS:
                key = f"{prefix}_{metric}"
                row[key] = _number(row[key])
                _require(row[key] is not None or metric.startswith("hvac_"),
                         f"{task_dir}:{hid}:{name}: missing {key}")
            flag = f"{prefix}_hvac_final_available"
            reason = f"{prefix}_hvac_final_unavailable_reason"
            _require(row[flag] in ("True", "False"), f"{task_dir}: invalid final-energy flag")
            row[flag] = row[flag] == "True"
            row[reason] = row[reason] or None
            for metric in ("hvac_final_kWh", "hvac_final_known_kWh",
                           *(f"hvac_{c}_kWh" for c in KNOWN_CARRIERS)):
                _require((row[f"{prefix}_{metric}"] is not None) == row[flag],
                         f"{task_dir}: inconsistent final-energy availability")
            _require(0 <= row[f"{prefix}_occupied_h"] <= (windows[name][1] - windows[name][0])/3600 + 1e-8,
                     f"{task_dir}: occupied time outside window")
            _require(row[f"{prefix}_occupied_cold_degree_hours"] >= -1e-10,
                     f"{task_dir}: negative absolute cold degree-hours")
    _union_rows(indexed, windows, unions, household_ids)
    return run_dir, checkpoint, indexed


def _ledger(task, schedule):
    task_dir = Path(task["output_dir"])
    ledger = _json(task_dir / "event_ledger.json")
    _require(ledger["task_id"] == task["task_id"] and ledger["schema"] == "event_ledger_v2"
             and ledger["ventilation_scenario_id"] == task["ventilation_scenario"]["id"]
             and ledger["ventilation_profile_sha256"] == task["ventilation_profile_sha256"],
             f"{task_dir}: event ledger identity mismatch")
    _require(ledger["full_cycle_check"]["status"] == "closed"
             and ledger["full_cycle_check"]["partition"] == schedule["partitions"],
             f"{task_dir}: event ledger lacks a closed evaluation partition")
    events = _indexed(ledger["events"], lambda e: e["event_id"], f"{task_dir} events",
                      {e["event_id"] for e in schedule["events"]})
    by_event = {}
    for spec in schedule["events"]:
        event_id = spec["event_id"]
        event = events[event_id]
        for field in ("start_s", "end_s"):
            _require(event[field] == spec[field], f"{task_dir}: event {field} changed")
        by_event[event_id] = _indexed(
            event["households"], lambda row: row["household_id"],
            f"{task_dir}:{event_id}", set(task["household_ids"]),
        )
    return by_event


def _trace_blocks(reader, household_ids):
    needed = ("temperature_start_C", "temperature_C", "comfort_low_C", "non_hvac_kW")
    for timestamp, rows in groupby(reader, key=lambda row: int(row["elapsed_s"])):
        per_h = _indexed(rows, lambda row: row["household_id"],
                         f"trace t={timestamp}", household_ids)
        end_times = set()
        for row in per_h.values():
            end = int(row["interval_end_s"])
            _require(end - timestamp == int(row["dt_s"]) and end > timestamp,
                     f"invalid compact trace interval t={timestamp}")
            end_times.add(end)
            _require(row["occupied"] in ("0", "1"), f"invalid occupancy t={timestamp}")
            row["occupied"] = row["occupied"] == "1"
            for field in needed:
                row[field] = _number(row[field])
                _require(row[field] is not None, f"missing {field} at t={timestamp}")
        _require(len(end_times) == 1, f"unmatched household interval ends t={timestamp}")
        yield timestamp, end_times.pop(), per_h


def _trace_metrics(run_dirs, household_ids, references, schedule, unions):
    """Synchronize six all-step traces and aggregate occupied temperatures."""
    windows = schedule["windows"]
    reverse_unions = defaultdict(list)
    for name, members in unions.items():
        for member in members:
            reverse_unions[member].append(name)
    evaluation_start, evaluation_end = windows["evaluation"]
    edges = sorted({edge for bounds in windows.values() for edge in bounds})
    first_peak = schedule["events"][0]["start_s"]
    recovery_events = {
        name: event for name, event in zip(unions["recovery_union"], schedule["events"])
    }
    levels = tuple(LEVELS)
    temp = {}
    recovery = {}
    with ExitStack() as stack:
        streams = []
        for level in levels:
            for arm in ARMS:
                path = run_dirs[level] / arm / "timeseries.csv.gz"
                file = stack.enter_context(gzip.open(path, "rt", newline="", encoding="utf-8"))
                streams.append(_trace_blocks(csv.DictReader(file), household_ids))
        previous_end = evaluation_start
        for group in zip_longest(*streams):
            _require(all(block is not None for block in group), "compact traces differ in length")
            start, end = _same([block[:2] for block in group], "compact trace time grid")
            _require(start == previous_end and end <= evaluation_end,
                     f"compact trace is discontinuous or outside evaluation at {start}")
            previous_end = end
            _require(not any(start < edge < end for edge in edges),
                     f"compact trace straddles a frozen window boundary at {start}")
            names = [name for name, (a, b) in windows.items() if a <= start < end <= b]
            names.extend(union for name in names.copy() for union in reverse_unions[name])
            recovering = next((name for name in names if name in recovery_events), None)
            duration_h = (end - start) / 3600
            for hid in household_ids:
                rows = [block[2][hid] for block in group]
                occupied = _same([r["occupied"] for r in rows], f"{hid} occupancy at {start}")
                _require(_same([r["comfort_low_C"] for r in rows], f"{hid} comfort reference")
                         == references[hid], f"{hid}: compact trace comfort reference changed")
                _same([r["non_hvac_kW"] for r in rows], f"{hid} replay load at {start}")
                start_t = [r["temperature_start_C"] for r in rows]
                end_t = [r["temperature_C"] for r in rows]
                if start < first_peak:
                    _require(max(start_t)-min(start_t) <= 1e-9 and max(end_t)-min(end_t) <= 1e-9,
                             f"{hid}: trajectories separated before the first treatment")
                for i, level in enumerate(levels):
                    no_start, dr_start = start_t[2*i:2*i+2]
                    no_end, dr_end = end_t[2*i:2*i+2]
                    if occupied:
                        for name in names:
                            r = temp.setdefault((level, hid, name), [0., math.inf, math.inf, 0., 0., 0.])
                            r[0] += duration_h
                            r[1] = min(r[1], no_start, no_end)
                            r[2] = min(r[2], dr_start, dr_end)
                            r[3] += (no_start + no_end) / 2 * duration_h
                            r[4] += (dr_start + dr_end) / 2 * duration_h
                            r[5] = max(r[5], no_start - dr_start, no_end - dr_end)
                    if recovering:
                        key = (level, hid, recovering)
                        # First sampled endpoint after the last exceedance gives
                        # time within tolerance through the end of observation.
                        r = recovery.setdefault(key, [None, False, dr_start - no_start, None])
                        if abs(dr_start - no_start) > RECOVERY_TOLERANCE_K:
                            r[0], r[1] = None, True
                        if abs(dr_end - no_end) > RECOVERY_TOLERANCE_K:
                            r[0], r[1] = None, True
                        elif r[0] is None:
                            r[0] = end if r[1] else start
                        r[3] = dr_end - no_end
    _require(previous_end == evaluation_end, "compact traces end before the evaluation boundary")
    return temp, recovery


def _contrast(row, current, ordinary, trace, ordinary_trace):
    for prefix, source, detail in (("", current, trace), ("ordinary_", ordinary, ordinary_trace)):
        for arm in ARMS.values():
            for name in (*METRICS, "hvac_final_available", "hvac_final_unavailable_reason"):
                key = f"{arm}_{name}"
                row[f"{prefix}{key}"] = source[key]
        for arm, i in (("no_dr", 1), ("dr", 2)):
            row[f"{prefix}{arm}_occupied_min_temperature_C"] = detail[i] if detail else None
            row[f"{prefix}{arm}_occupied_mean_temperature_C"] = (
                detail[i+2]/detail[0] if detail else None
            )
        row[f"{prefix}max_dr_extra_cooling_while_occupied_K"] = detail[5] if detail else None
    for metric in COMPARE_METRICS:
        n, d = row[f"no_dr_{metric}"], row[f"dr_{metric}"]
        bn, bd = row[f"ordinary_no_dr_{metric}"], row[f"ordinary_dr_{metric}"]
        dr_cost = _difference(d, n)
        ordinary_cost = _difference(bd, bn)
        row[f"dr_delta_{metric}"] = dr_cost
        row[f"ordinary_dr_delta_{metric}"] = ordinary_cost
        row[f"ventilation_only_delta_{metric}"] = _difference(n, bn)
        row[f"ventilation_with_dr_delta_{metric}"] = _difference(d, bd)
        row[f"joint_delta_vs_ordinary_no_dr_{metric}"] = _difference(d, bn)
        row[f"interaction_delta_{metric}"] = _difference(dr_cost, ordinary_cost)


def _group_mean(rows, fields, key_fields):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[k] for k in key_fields)].append(row)
    for key, group in groups.items():
        out = dict(zip(key_fields, key))
        out["observations"] = len(group)
        for field in fields:
            values = [r[field] for r in group if r[field] is not None]
            out[field] = math.fsum(values)/len(values) if values else None
            out[f"{field}_available"] = len(values)
        yield out


def _distribution(rows, fields, base_keys, unit):
    groups = defaultdict(list)
    for row in rows:
        group = tuple(row[k] for k in base_keys)
        groups[(group, "all", None)].append(row)
        if "winter_comfort_category" in row:
            groups[(group, "winter_comfort", row["winter_comfort_category"])].append(row)
    for (key, grouping, category), group in groups.items():
        for metric in fields:
            values = [row[metric] for row in group if row[metric] is not None]
            q = np.quantile(values, (0, 0.1, 0.5, 0.9, 1)) if values else [None] * 5
            yield {
                **dict(zip(base_keys, key)), "unit": unit, "grouping": grouping,
                "winter_comfort_category": category, "metric": metric,
                "total_units": len(group), "available_units": len(values),
                "zero_units": (sum(abs(v) <= 1e-10 for v in values) if values else None),
                "mean": (math.fsum(values)/len(values) if values else None),
                **dict(zip(("min", "p10", "median", "p90", "max"), q)),
            }




def _design(matrices, verified):
    matrix_fields = ("base_seed", "base_commit", "thermal_seed", "profile_version", "scenarios",
                     "assumptions", "windows", "physics_substep_s", "decision_check_s",
                     "schedule_profile_sha256", "thermal_profile_sha256", "equipment_profile_sha256",
                     "source_hashes", "reference_hashes", "sample_design")
    designs = {}
    profiles = {}
    for level, matrix_path in matrices.items():
        base = matrix_path.parent
        matrix = _json(matrix_path)
        _require(matrix["ventilation_scenario"] == scenario_metadata(level),
                 f"{matrix_path}: expected {level} ventilation identity")
        inputs = _files(matrix["input_hashes"], base, verified)
        _require(bool(matrix["source_hashes"]), f"{matrix_path}: lacks frozen source hashes")
        _files(matrix["source_hashes"], base / "source_snapshot", verified)
        _files(matrix["reference_hashes"], base, verified)
        verify_matrix(matrix, base)
        treatment_path = (base / matrix["ventilation_profile"]).resolve()
        designs[level] = (matrix, inputs, treatment_path)
        source_tasks = _indexed(matrix["tasks"], _trial_key, f"{level} simulated draws")
        _indexed(matrix["tasks"], lambda task: task["task_id"], f"{level} task IDs")
        _require(bool(source_tasks), f"{matrix_path}: has no pairs to analyse")
        tasks = {}
        for key, raw in source_tasks.items():
            _require(_digest({k: v for k, v in raw.items() if k != "task_sha256"}) == raw["task_sha256"],
                     f"{level} {raw['task_id']}: frozen task fingerprint changed")
            task = _resolve_task(raw, base)
            ids = set(matrix["selected_ids"])
            _require(len(ids) == len(matrix["selected_ids"]) and ids
                     and set(task["household_ids"]) == ids and len(task["household_ids"]) == len(ids),
                     f"{level} {task['task_id']}: task household cohort differs from matrix")
            for field in ("thermal_profile", "equipment_profile", "schedule_profile", "ventilation_profile"):
                _require(Path(task[field]).resolve() in inputs, f"{level}: {field} is missing from frozen inputs")
            tasks[key] = task
        profiles[level] = load_profile(next(iter(tasks.values())))
        designs[level] += (tasks,)
    for field in matrix_fields:
        _same([m[field] for m, _, _, _ in designs.values()], field)
    household_ids = _same([set(m["selected_ids"]) for m, _, _, _ in designs.values()], "selected cohorts")
    _same([set(tasks) for _, _, _, tasks in designs.values()], "simulated draws")
    _same([
        Counter((path.name, digest) for path, digest in inputs.items() if path != treatment)
        for _, inputs, treatment, _ in designs.values()
    ], "frozen input files (replay, weather, cohorts and profiles)")
    for field in ("replay_sha256", "source_context", "schedule_profile_sha256", "area_m2_by_household"):
        _same([p[field] for p in profiles.values()], field)
    for field in ("winter_comfort_category_by_household", "winter_comfort_source"):
        _same([p.get(field) for p in profiles.values()], field)
    for level, profile in profiles.items():
        fields = ("event_id", "start_s", "end_s", "occupied_seconds_by_household")
        _require([{f: w[f] for f in fields} for w in profile["windows"]] ==
                 [{f: w[f] for f in fields} for w in profiles["ordinary"]["windows"]],
                 f"{level}: ventilation profile uses unmatched exposure windows")
    return designs, profiles, household_ids


def _matched_pair_configs(designs, key, schedule):
    configurations = {}
    for level, (matrix, inputs, _, all_tasks) in designs.items():
        task = all_tasks[key]
        configs = {}
        for arm in ARMS:
            cfg_path = Path(task[f"{arm}_config"])
            _require(sha256(cfg_path) == task[f"{arm}_sha256"],
                     f"{cfg_path}: frozen {arm} config changed")
            configs[arm] = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        _verify_task_profiles(task, configs)
        verify_task(task, configs, schedule)
        no, events = _config_comparison(task, configs, inputs)
        _require(events == dr_event_list(schedule), f"{level}: with-DR event list differs")
        _require(no["scenario"]["seed_spec"]["base_seed"] == matrix["base_seed"]
                 and no["scenario"]["seed_spec"]["replicate_id"] == task["replicate_id"],
                 f"{level}: effective behavior seed differs from matrix")
        configurations[level] = no
    return _same(list(configurations.values()), f"{key} effective controls, seeds and sources")


def _schedule(task):
    profile = load_schedule_profile(task["schedule_profile"], task["schedule_profile_sha256"])
    _require(profile["schedule_recipe"] == "daily_peak_17_22_v1"
             and profile["local_window"] == "17:00-22:00" and profile["event_days"] == 7
             and len(profile["events"]) == 7,
             "analysis requires seven consecutive 17:00–22:00 local peaks")
    peaks = [f"event_{i}" for i in range(1, 8)]
    recovery = [*(f"gap_{i}" for i in range(1, 7)), "post_recovery"]
    for i, (event, p, r) in enumerate(zip(profile["events"], peaks, recovery)):
        _require(profile["windows"][p] == [event["start_s"], event["end_s"]],
                 "frozen event window does not match event endpoints")
        next_start = (profile["events"][i+1]["start_s"] if i < 6 else profile["evaluation_end_s"])
        _require(profile["windows"][r] == [event["end_s"], next_start],
                 "frozen recovery window does not match observation endpoints")
    return profile, {"peak_union": peaks, "recovery_union": recovery}


def _window_metadata(schedule, unions):
    windows = {
        name: {"window_start_s": a, "window_end_s": b, "window_duration_h": (b-a)/3600,
               "window_parts": name, "event_id": None}
        for name, (a, b) in schedule["windows"].items()
    }
    for event, p, r in zip(schedule["events"], unions["peak_union"], unions["recovery_union"]):
        windows[p]["event_id"] = windows[r]["event_id"] = event["event_id"]
    for name, parts in unions.items():
        windows[name] = {
            "window_start_s": None, "window_end_s": None,
            "window_duration_h": math.fsum(windows[p]["window_duration_h"] for p in parts),
            "window_parts": "|".join(parts), "event_id": None,
        }
    return windows


def _survey_metadata(first_profile, inputs, household_ids):
    archived_labels, archived_evidence = _survey(inputs, household_ids)
    frozen_labels = first_profile.get("winter_comfort_category_by_household")
    frozen_evidence = first_profile.get("winter_comfort_source")
    if frozen_labels is None:
        return archived_labels, archived_evidence
    _require(set(frozen_labels) == household_ids, "frozen winter survey category coverage differs")
    _require(all(value is None or value in COMFORT.values() for value in frozen_labels.values()),
             "unknown winter survey category")
    if archived_labels:
        _require(frozen_labels == archived_labels, "frozen winter categories differ from the verified survey")
    _require(frozen_evidence["source_field"] == "comfort_winter",
             "frozen winter survey grouping lacks source evidence")
    return frozen_labels, frozen_evidence


def _case_rows(keys, designs, profiles, household_ids, schedule, unions, windows, categories, exposure):
    household_results, recovery_results = [], []
    for key in keys:
        cfg = _matched_pair_configs(designs, key, schedule)["scenario"]
        people = _indexed(cfg["persons"], lambda p: p["household_id"], "scenario people", household_ids)
        references = {hid: _number(person["comfort_low_C"]) for hid, person in people.items()}
        _require(all(v is not None for v in references.values()), "missing comfort reference")
        arm_data = {}
        run_dirs, checkpoints, ledgers = {}, {}, {}
        for level, (_, _, _, all_tasks) in designs.items():
            task = all_tasks[key]
            run_dirs[level], checkpoints[level], arm_data[level] = _paired_metrics(
                task, schedule["windows"], unions
            )
            ledgers[level] = _ledger(task, schedule)
        _same(list(checkpoints.values()), f"{key} warmup states")
        trace, recovery = _trace_metrics(run_dirs, household_ids, references, schedule, unions)

        for hid in sorted(household_ids):
            common = {
                "scenario_id": key[0], "replicate_id": key[1], "thermal_realization_id": key[2],
                "household_id": hid, "winter_comfort_category": categories.get(hid),
                "comfort_lower_reference_C": references[hid],
            }
            for level, full_ach in LEVELS.items():
                identifying = {**common, "ventilation_level": level,
                               "full_occupancy_extra_ach_h_inv": full_ach}
                for window, metadata in windows.items():
                    current = arm_data[level][hid, window]
                    ordinary = arm_data["ordinary"][hid, window]
                    detail = trace.get((level, hid, window))
                    occupied_h = detail[0] if detail else 0.
                    _require(all(math.isclose(current[f"{arm}_occupied_h"], occupied_h, abs_tol=1e-8)
                                 for arm in ARMS.values()),
                             f"{key}:{level}:{hid}:{window}: paired occupied time differs from compact trace")
                    report = {**identifying, "window": window, **metadata}
                    report["peak_occupied_fraction"] = None
                    report["scenario_window_extra_ach_h_inv"] = None
                    report["scenario_window_extra_heat_loss_W_K"] = None
                    if window in exposure:
                        frozen = exposure[window]
                        _require(math.isclose(occupied_h*3600, frozen["occupied_seconds_by_household"][hid],
                                              abs_tol=1e-6),
                                 f"{key}:{hid}:{window}: occupied peak time differs from frozen replay")
                        extra_ach = full_ach * (frozen["occupied_seconds_by_household"][hid] / frozen["total_peak_s"])
                        treatment = profiles[level]
                        report["peak_occupied_fraction"] = frozen["occupied_seconds_by_household"][hid] / frozen["total_peak_s"]
                        report["scenario_window_extra_ach_h_inv"] = extra_ach
                        report["scenario_window_extra_heat_loss_W_K"] = (
                            extra_ach * treatment["area_m2_by_household"][hid]
                            * treatment["ventilation_scenario"]["ceiling_height_m"]
                            * treatment["ventilation_scenario"]["heat_loss_factor_Wh_m3_K"]
                        )
                    _contrast(report, current, ordinary, detail, trace.get(("ordinary", hid, window)))
                    household_results.append(report)
                for event, window in zip(schedule["events"], unions["recovery_union"]):
                    event_id = event["event_id"]
                    stable_at, exceeded, start_delta, end_delta = recovery[level, hid, window]
                    observation_start, observation_end = schedule["windows"][window]
                    ledger = ledgers[level][event_id][hid]
                    restore_times = [
                        entry["elapsed_s"] for entry in ledger["restore"]
                        if entry["executed"] and entry["elapsed_s"] is not None
                    ]
                    recovery_results.append({
                        **identifying, "event_id": event_id, "recovery_window": window,
                        "observation_start_s": observation_start, "observation_end_s": observation_end,
                        "observation_limit_h": (observation_end - observation_start)/3600,
                        "dr_minus_no_dr_temperature_at_event_end_K": start_delta,
                        "dr_minus_no_dr_temperature_at_observation_end_K": end_delta,
                        "thermal_recovery_status": ("right_censored" if stable_at is None else
                                                    "recovered" if exceeded else "within_tolerance_throughout"),
                        "hours_to_sustained_recovery": (stable_at - observation_start)/3600 if stable_at is not None else None,
                        "dr_event_status": ledger["event_status"],
                        "dr_target_restore_state": ledger["restore_state"],
                        "dr_target_restore_elapsed_s": min(restore_times) if restore_times else None,
                    })

    return household_results, recovery_results


def _append_csv(path, rows):
    rows = iter(rows)
    first = next(rows, None)
    if first is None:
        return
    has_header = path.exists()
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(first))
        if not has_header:
            writer.writeheader()
        writer.writerows(chain((first,), rows))


def analyse(matrices, output_dir):
    matrices = {level: Path(matrices[level]).resolve() for level in LEVELS}
    designs, profiles, household_ids = _design(matrices, {})
    _, inputs, _, tasks = designs["ordinary"]
    schedule, unions = _schedule(next(iter(tasks.values())))
    windows = _window_metadata(schedule, unions)
    categories, survey = _survey_metadata(profiles["ordinary"], inputs, household_ids)
    exposure = {
        name: window for name, window in zip(unions["peak_union"], profiles["ordinary"]["windows"])
    }
    primary_metrics = ("occupied_cold_degree_hours", "occupied_h", "occupied_min_temperature_C",
                       "occupied_mean_temperature_C", "thermal_kWh", "hvac_final_kWh",
                       "hvac_electricity_kWh")
    report_prefixes = ("no_dr", "dr", "ordinary_no_dr", "ordinary_dr", "dr_delta",
                       "ventilation_only_delta", "ventilation_with_dr_delta",
                       "joint_delta_vs_ordinary_no_dr", "interaction_delta")
    summary_fields = tuple(f"{p}_{m}" for p in report_prefixes for m in primary_metrics) + (
        "max_dr_extra_cooling_while_occupied_K", "ordinary_max_dr_extra_cooling_while_occupied_K",
    )
    base_keys = ("scenario_id", "ventilation_level", "window")
    recovery_metrics = ("hours_to_sustained_recovery", "dr_minus_no_dr_temperature_at_event_end_K",
                        "dr_minus_no_dr_temperature_at_observation_end_K")
    counts = Counter()
    recovery_status = Counter()
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".occupied_peak_", dir=output_dir) as staged:
        stage = Path(staged)
        for _, keys in groupby(sorted(tasks), key=lambda key: key[0]):
            household_results, recovery_results = _case_rows(
                keys, designs, profiles, household_ids, schedule, unions, windows, categories, exposure,
            )
            counts["household_windows"] += len(household_results)
            counts["household_recovery"] += len(recovery_results)
            recovery_status.update(r["thermal_recovery_status"] for r in recovery_results)
            draw_means = list(_group_mean(household_results, summary_fields,
                                         (*base_keys, "replicate_id", "thermal_realization_id")))
            household_means = list(_group_mean(household_results, summary_fields,
                                               (*base_keys, "household_id", "winter_comfort_category")))
            _append_csv(stage / "factorial_household_windows.csv", household_results)
            _append_csv(stage / "recovery_household_events.csv", recovery_results)
            _append_csv(stage / "draw_window_means.csv", draw_means)
            _append_csv(stage / "household_window_means.csv", household_means)
            _append_csv(stage / "distribution_summary.csv", (
                row for records, unit in ((household_results, "household_draw"),
                                          (draw_means, "draw_mean"), (household_means, "household_mean"))
                for row in _distribution(records, summary_fields, base_keys, unit)
            ))
            _append_csv(stage / "recovery_distribution.csv", _distribution(
                recovery_results, recovery_metrics, ("scenario_id", "ventilation_level", "event_id"),
                "household_draw"))
        for path in stage.iterdir():
            path.replace(output_dir / path.name)
    save_json(output_dir / "comparison_manifest.json", {
        "schema": "occupied_peak_factorial_v1",
        "matrices": {level: {"path": str(path), "sha256": sha256(path)}
                     for level, path in matrices.items()},
        "schedule_profile_sha256": profiles["ordinary"]["schedule_profile_sha256"],
        "replay_sha256": profiles["ordinary"]["replay_sha256"],
        "household_count": len(household_ids),
        "matched_simulation_pairs_per_level": len(tasks),
        "matched_draw_count": len({key[1:] for key in tasks}),
        "event_count": len(schedule["events"]),
        "household_window_rows": counts["household_windows"],
        "household_event_recovery_rows": counts["household_recovery"],
        "survey_grouping": survey,
        "design": "Purposive, unweighted household sample. Draws share effective controls, profiles, seeds and replay.",
        "cold_exposure": "Occupied degree-hours below the fixed per-person lower comfort reference in K·h.",
        "dr_delta": "With DR minus the paired no-DR arm at the same ventilation level.",
        "ventilation_only_delta": "Scenario no-DR arm minus ordinary ventilation without DR.",
        "ventilation_with_dr_delta": "Scenario with-DR arm minus ordinary ventilation with DR.",
        "joint_delta_vs_ordinary_no_dr": "Scenario with-DR arm minus ordinary ventilation without DR.",
        "interaction_delta": "Scenario DR delta minus ordinary ventilation DR delta.",
        "temperature": "Occupied means integrate compact step endpoints linearly. Maximum extra cooling clips negative no-DR minus DR temperature gaps to zero; occupied minima and excursions refer to sampled endpoints.",
        "recovery": {
            "tolerance_K": RECOVERY_TOLERANCE_K,
            "method": "First compact endpoint within tolerance that remains within it through the next peak start or observation end. Right-censored times are null. The target restore status is recorded separately.",
            "all_household_event_draws_by_thermal_status": dict(recovery_status),
        },
        "energy": "Thermal kWh is delivered heat. HVAC final energy and carrier components use completed-pair availability; unavailable values remain null.",
        "distribution": "Zero observations contribute to the denominator. Available units count numeric observations; household and draw means use available paired values. Quantiles describe the simulated sample.",
    })


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for level in LEVELS:
        parser.add_argument(f"--{level}", type=Path, required=True, help=f"{level} matrix.json")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    analyse({level: getattr(args, level) for level in LEVELS}, args.output_dir)


if __name__ == "__main__":
    main()
