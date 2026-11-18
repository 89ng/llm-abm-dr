"""Freeze the occupied-evening ventilation sensitivity from the runtime replay."""
from __future__ import annotations

import json
import math
from pathlib import Path

import yaml

from ..behavior.adapters.hvac15min import DAY_S, load_15min
from ..behavior.adapters.trace import sha256_file
from ..config import resolve_path

VENTILATION_ACH = {"ordinary": 0.0, "moderate": 0.2, "strong": 0.5}
PROFILE_NAME = "ventilation_profile.json"
_PROFILE_SCHEMA = "occupied_peak_ventilation_v1"
_CELL_S = 900


def scenario_metadata(scenario_id):
    if scenario_id not in VENTILATION_ACH:
        raise ValueError(f"unknown ventilation scenario {scenario_id!r}")
    return dict(
        id=scenario_id,
        full_occupancy_extra_ach_h_inv=VENTILATION_ACH[scenario_id],
        ceiling_height_m=2.5,
        heat_loss_factor_Wh_m3_K=0.33,
        application="daily_peak_interval",
    )


def _source_context(config):
    source = config["closed_loop"]["source"]
    if source["kind"] != "hvac15min" or source.get("expand_to_members"):
        raise ValueError("occupied peak requires household-presence HVAC replay")
    return dict(
        calendar_start=config["scenario"]["calendar_start"],
        calendar_timezone=config["scenario"]["calendar_timezone"],
        source_run_id=source["source_run_id"],
        day_origin_s=int(source.get("day_origin_s", 0)),
        tile_days=int(source["tile_days"]),
    )


def _areas(config, ids):
    overrides = config["closed_loop"]["household_overrides"]
    area = {hid: float(overrides[hid]["area_m2"]) for hid in ids}
    if any(not math.isfinite(value) or value <= 0 for value in area.values()):
        raise ValueError("occupied peak requires a positive runtime floor area per household")
    return area


def _occupied_seconds(rows, start_s, end_s, *, day_origin_s, tile_days):
    """Intersect half-open replay cells with the peak, rejecting gaps and overlaps."""
    first_day = (start_s - day_origin_s) // DAY_S
    last_day = (end_s - 1 - day_origin_s) // DAY_S
    if first_day < 0 or last_day >= tile_days:
        raise ValueError("peak interval extends beyond declared replay coverage")
    cursor = start_s
    occupied_s = 0
    for day in range(first_day, last_day + 1):
        day_start = day_origin_s + day * DAY_S
        for row in rows:
            if not 0 <= row.start_s < DAY_S or row.start_s % _CELL_S:
                raise ValueError("invalid HVAC replay cell start")
            overlap_start = max(start_s, day_start + row.start_s)
            overlap_end = min(end_s, day_start + row.start_s + _CELL_S)
            if overlap_start >= overlap_end:
                continue
            if overlap_start != cursor or row.occupancy is None:
                raise ValueError("peak replay occupancy is missing or overlapping")
            if row.occupancy:
                occupied_s += overlap_end - overlap_start
            cursor = overlap_end
    if cursor != end_s:
        raise ValueError("peak replay occupancy coverage is incomplete")
    return occupied_s


def _peak_windows(source_path, source_context, schedule, ids, full_ach):
    index = load_15min(source_path, set(ids))
    windows = []
    for event in schedule["events"]:
        start_s, end_s = event["start_s"], event["end_s"]
        occupied = {}
        for hid in ids:
            try:
                occupied[hid] = _occupied_seconds(
                    index.get(hid, ()), start_s, end_s,
                    day_origin_s=source_context["day_origin_s"],
                    tile_days=source_context["tile_days"])
            except ValueError as exc:
                raise ValueError(f"{event['event_id']} household {hid}: {exc}") from exc
        duration = end_s - start_s
        windows.append(dict(
            event_id=event["event_id"], occurrence_date=event["occurrence_date"],
            start_s=start_s, end_s=end_s, total_peak_s=duration,
            occupied_seconds_by_household=occupied,
            extra_ach_by_household={hid: full_ach * (seconds / duration)
                                    for hid, seconds in occupied.items()},
        ))
    return windows


def freeze_profile(scenario_id, config, schedule, schedule_sha256, replay_sha256):
    if schedule["schedule_recipe"] != "daily_peak_17_22_v1":
        raise ValueError("occupied peak ventilation requires the daily_peak_17_22_v1 schedule")
    source_context = _source_context(config)
    source_path = Path(config["closed_loop"]["source"]["path"])
    if sha256_file(source_path) != replay_sha256:
        raise ValueError("authoritative occupancy replay changed while preparing the study")
    ids = config["closed_loop"]["source"]["household_ids"]
    metadata = scenario_metadata(scenario_id)
    return dict(
        schema=_PROFILE_SCHEMA,
        ventilation_scenario=metadata,
        schedule_profile_sha256=schedule_sha256,
        replay_sha256=replay_sha256,
        source_context=source_context,
        area_m2_by_household=_areas(config, ids),
        windows=_peak_windows(source_path, source_context, schedule, ids,
                              metadata["full_occupancy_extra_ach_h_inv"]),
    )


def runtime_wiring(profile):
    """The ordinary baseline retains its exact legacy thermal configuration."""
    if profile["ventilation_scenario"]["id"] == "ordinary":
        return None
    windows = []
    for window in profile["windows"]:
        windows.append(dict(
            start_s=window["start_s"], end_s=window["end_s"],
            extra_ach_by_household={
                hid: ach for hid, ach in window["extra_ach_by_household"].items()
                if ach > 0
            },
        ))
    return dict(windows=windows)


def load_profile(task):
    path = Path(task["ventilation_profile"])
    if sha256_file(path) != task["ventilation_profile_sha256"]:
        raise ValueError("frozen ventilation profile changed")
    profile = json.loads(path.read_text(encoding="utf-8"))
    metadata = task["ventilation_scenario"]
    if (profile["schema"] != _PROFILE_SCHEMA
            or metadata != scenario_metadata(metadata["id"])
            or profile["ventilation_scenario"] != metadata
            or profile["schedule_profile_sha256"] != task["schedule_profile_sha256"]):
        raise ValueError("task ventilation identity differs from frozen profile")
    return profile


def verify_task(task, configs, schedule):
    fields = ("ventilation_scenario", "ventilation_profile", "ventilation_profile_sha256")
    present = [field for field in fields if task.get(field) is not None]
    if not present:
        if any("extra_ventilation" in cfg["closed_loop"] for cfg in configs.values()):
            raise ValueError("study ventilation wiring requires a frozen ventilation profile")
        return
    if len(present) != len(fields) or schedule is None:
        raise ValueError("incomplete frozen study ventilation identity")
    profile = load_profile(task)
    full_ach = profile["ventilation_scenario"]["full_occupancy_extra_ach_h_inv"]
    ids = set(task["household_ids"])
    if set(profile["winter_comfort_category_by_household"]) != ids:
        raise ValueError("frozen winter comfort category coverage differs from task")
    windows = profile["windows"]
    if schedule["schedule_recipe"] != "daily_peak_17_22_v1" or len(windows) != len(schedule["events"]):
        raise ValueError("frozen ventilation requires one interval per daily peak")
    for window, event in zip(windows, schedule["events"]):
        if any(window[key] != event[key] for key in ("event_id", "occurrence_date", "start_s", "end_s")):
            raise ValueError("ventilation window differs from frozen daily peak")
        duration = window["end_s"] - window["start_s"]
        occupied = window["occupied_seconds_by_household"]
        if (duration <= 0 or window["total_peak_s"] != duration or set(occupied) != ids
                or any(type(seconds) is not int or not 0 <= seconds <= duration
                       for seconds in occupied.values())
                or window["extra_ach_by_household"] != {
                    hid: full_ach * (seconds / duration) for hid, seconds in occupied.items()
                }):
            raise ValueError("frozen ventilation occupancy or ACH is inconsistent")
    expected = runtime_wiring(profile)
    for arm, cfg in configs.items():
        if (cfg["closed_loop"].get("extra_ventilation") != expected
                or _source_context(cfg) != profile["source_context"]
                or set(cfg["closed_loop"]["source"]["household_ids"]) != ids
                or _areas(cfg, ids) != profile["area_m2_by_household"]):
            raise ValueError(f"{arm}: wiring differs from frozen ventilation profile")
        step = cfg["scenario"]["decision_check_s"]
        horizon = cfg["scenario"]["horizon_s"]
        if any(end > horizon or start % step or (end != horizon and end % step)
               for start, end in ((w["start_s"], w["end_s"]) for w in windows)):
            raise ValueError(f"{arm}: daily peak must align with the decision grid")


def verify_matrix(matrix, base_dir):
    """Bind the authoritative or exported replay to the matrix profile and tasks."""
    metadata = matrix.get("ventilation_scenario")
    tasks = matrix["tasks"]
    if not metadata:
        if any(task.get("ventilation_scenario") for task in tasks):
            raise ValueError("matrix lacks task ventilation identity")
        return
    base_dir = Path(base_dir)
    profile_ref = matrix["ventilation_profile"]
    profile_sha = matrix["ventilation_profile_sha256"]
    if (not tasks or matrix["input_hashes"].get(profile_ref) != profile_sha
            or any(task.get("ventilation_scenario") != metadata
                   or task.get("ventilation_profile") != profile_ref
                   or task.get("ventilation_profile_sha256") != profile_sha for task in tasks)):
        raise ValueError("matrix and task ventilation identities differ")
    profile = load_profile(dict(tasks[0], ventilation_profile=base_dir / profile_ref))
    run_config_path = base_dir / tasks[0]["no_dr_config"]
    config = yaml.safe_load(run_config_path.read_text(encoding="utf-8"))
    source_path = resolve_path(config["closed_loop"]["source"]["path"],
                               run_config_path.parent, base_dir / tasks[0]["repo_root"])
    bound_inputs = {(base_dir / raw).resolve(): digest
                    for raw, digest in matrix["input_hashes"].items()}
    original = (matrix.get("portable") or {}).get("original_input_hashes", {})
    winter = profile["winter_comfort_source"]
    known_hashes = set(bound_inputs.values()) | set(original.values())
    if (winter["source_field"] != "comfort_winter" or winter["overall_field"] is not None
            or winter["raw_survey_sha256"] not in known_hashes
            or winter["crosswalk_sha256"] not in known_hashes):
        raise ValueError("frozen winter comfort survey source identity differs")
    source_digest = bound_inputs.get(source_path.resolve())
    if source_digest == profile["replay_sha256"]:
        return
    if not source_digest or profile["replay_sha256"] not in original.values():
        raise ValueError("frozen study ventilation replay identity differs from the runtime replay")
    # Portable CSV omits unrelated households and fields. Verify its actual
    # occupied durations against the authoritative replay before running it.
    ids = tasks[0]["household_ids"]
    if _peak_windows(source_path, _source_context(config),
                     {"events": profile["windows"]}, ids,
                     metadata["full_occupancy_extra_ach_h_inv"]) != profile["windows"]:
        raise ValueError("portable replay occupancy differs from the frozen profile")
