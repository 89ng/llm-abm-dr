"""Frozen, offline DR/no-DR orchestration over the existing shared runner.

Each pair deliberately shares the runner run_id and a common warmup checkpoint;
the immutable task/arm/path tuple identifies an experimental arm. No DR
execution, arbitration, comfort integration or thermal stepping is implemented
here. Failed attempts retain their evidence; completed tasks can be skipped.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import gzip
import hashlib
import json
import os
import shutil
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import yaml

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import run_closed_loop
from .metrics import extract_run, jsonlines, pair_metrics, write_csv
from . import ventilation as vent


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            digest.update(block)
    return digest.hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def retain_trace(run_dir, *, full, metrics_processed=True):
    """Compact only files created inside this study's own run directory."""
    root = Path(run_dir).resolve()
    records = []
    for path in sorted((root / "trace").glob("*.jsonl")):
        if not path.resolve().is_relative_to(root):
            raise ValueError("trace path escaped run directory")
        records.append(dict(file=path.name, bytes=path.stat().st_size, sha256=sha256(path)))
        if full:
            with path.open("rb") as src, gzip.open(str(path)+".gz", "wb", compresslevel=5) as dst:
                shutil.copyfileobj(src, dst)
        path.unlink()
    save_json(root / "trace_retention.json", dict(
        policy="lossless_gzip" if full else (
            "full_step_metrics_and_compact_series" if metrics_processed else "warmup_final_checkpoint_only"),
        full_resolution_processed=metrics_processed, original_files=records,
    ))
    return sum(r["bytes"] for r in records)


def _resolve_task(task, base_dir):
    """Resolve bundle-relative task paths against the matrix directory.

    Portable bundles store config/output/repo/shared-warmup paths relative
    to the matrix location so the whole bundle can be relocated. Absolute
    paths (the local authoritative study) pass through unchanged.
    """
    if base_dir is None:
        return task
    task = copy.deepcopy(task)
    base = Path(base_dir)
    def rel(value):
        p = Path(str(value))
        return str(p if p.is_absolute() else (base / p).resolve())
    for key in ("output_dir", "no_dr_config", "with_dr_config", "repo_root"):
        task[key] = rel(task[key])
    for key in ("thermal_profile", "equipment_profile", "schedule_profile",
                "ventilation_profile"):
        if task.get(key):
            task[key] = rel(task[key])
    shared = task.get("shared_warmup")
    if shared:
        shared["checkpoint"] = rel(shared["checkpoint"])
        shared["config"] = rel(shared["config"])
        if shared.get("portable_weather"):
            shared["portable_weather"]["path"] = rel(shared["portable_weather"]["path"])
    return task


def _warmup_config(no_dr, task):
    """Retain baseline heating and replay before the first treatment window."""
    warm = copy.deepcopy(no_dr)
    warm["scenario"]["horizon_s"] = task["windows"]["evaluation"][0]
    if task.get("warmup_decision_check_s"):
        warm["scenario"]["decision_check_s"] = int(task["warmup_decision_check_s"])
    warm["closed_loop"].pop("extra_ventilation", None)
    return warm


def _config_signature(cfg):
    """Everything that defines warmup physics and context.

    Horizon, decision grid and output path are the only legal differences
    between a shared-warmup source config and the evaluation config that
    forks it. Effective C/H/P, carriers, conversion assumptions, event
    list, policy profiles and input paths are all bound by this signature.
    """
    signature = copy.deepcopy(cfg)
    signature["scenario"]["horizon_s"] = None
    signature["scenario"]["decision_check_s"] = None
    signature["outputs_dir"] = None
    # Input *paths* may be spelled differently after relocation; identity is
    # bound by content hashes (input_hashes/checkpoint weather sha256), not
    # by path spelling. Everything else must match exactly.
    weather = signature["scenario"].get("weather") or {}
    if "epw_path" in weather:
        weather["epw_path"] = None
    source = signature["closed_loop"].get("source") or {}
    if "path" in source:
        source["path"] = None
    # An absent event list and an explicit empty list are the same
    # warmup contract; non-empty lists still compare element-wise.
    if not signature["closed_loop"].get("dr_events"):
        signature["closed_loop"]["dr_events"] = []
    return signature


def _input_path(cfg, kind):
    if kind == "source":
        return (cfg.get("closed_loop") or {}).get("source", {}).get("path")
    return (cfg.get("scenario") or {}).get("weather", {}).get("epw_path")


def _verify_warmup_compatible(warm_cfg, eval_cfg, *,
                              warm_base=None, eval_base=None,
                              repo_root=None):
    if _config_signature(warm_cfg) != _config_signature(eval_cfg):
        raise ValueError(
            "shared warmup physics/context differs from the evaluation "
            "configuration; a changed C/H/P, carrier, controller or input "
            "requires a new warmup")
    # Schedule identity: new-schema configs carry the frozen-schedule
    # binding written by prepare; when both sides name it, the values
    # must agree. Legacy configs carry no binding — the signature above
    # already binds the full event list and every schedule parameter, so
    # same-task reuse is still provable.
    si_warm = (warm_cfg.get("closed_loop") or {}).get("schedule_identity")
    si_eval = (eval_cfg.get("closed_loop") or {}).get("schedule_identity")
    if (si_warm or si_eval) and si_warm != si_eval:
        raise ValueError(
            "shared warmup schedule identity differs from the evaluation "
            "configuration")
    # Input identity is content-bound: differently spelled source or
    # weather paths must hash to the same bytes, and an unreadable file
    # can never be proven identical.
    root = Path(repo_root).resolve() if repo_root else None
    for kind in ("source", "weather"):
        warm_raw, eval_raw = (_input_path(warm_cfg, kind),
                              _input_path(eval_cfg, kind))
        if warm_raw == eval_raw:
            continue
        if not warm_raw or not eval_raw:
            raise ValueError(
                f"warmup {kind} input path missing on one side; content "
                "identity cannot be proven")
        # A copied warmup config may keep a path that was relative to its
        # original config directory (e.g. '../inputs' inside a portable
        # bundle). Walk the config file's directory ancestry — bundle
        # inputs live at the bundle root, not beside nested warmup
        # configs — and accept the first ancestor under which the file
        # provably exists.
        def _locate(raw, base):
            raw_path = Path(raw)
            if raw_path.is_absolute():
                return raw_path if raw_path.is_file() else None
            bases = []
            if base is not None:
                base = Path(base).resolve()
                bases = [base, *base.parents]
            if root is not None:
                bases += [root, *Path(root).resolve().parents]
            for b in bases:
                cand = (b / raw_path).resolve()
                if cand.is_file():
                    return cand
            return None
        warm_path = _locate(warm_raw, warm_base)
        eval_path = _locate(eval_raw, eval_base)
        if warm_path is None or eval_path is None:
            raise ValueError(
                f"warmup {kind} input cannot be read at both spellings; "
                "content identity cannot be proven")
        if sha256(warm_path) != sha256(eval_path):
            raise ValueError(
                f"warmup {kind} input content differs between path "
                "spellings; reuse rejected")


_PROFILE_FIELDS = ("thermal_profile", "thermal_profile_sha256",
                   "equipment_profile", "equipment_profile_sha256",
                   "schedule_profile", "schedule_profile_sha256")


# Recipes that mark a task as new-schema even when the profile fields
# themselves were stripped — a new-schema task may never downgrade to
# the legacy code path.
_LEGACY_RECIPES = {"thermal_recipe": "legacy",
                   "equipment_recipe": "legacy_qb_first_v1",
                   "schedule_recipe": "legacy_single_evening_v1"}


def _verify_task_profiles(task, configs):
    """Bind frozen thermal/equipment/schedule profiles to the arm configs.

    A task is new-schema when it carries any profile field, any
    non-legacy recipe, or configs carrying a frozen ``schedule_identity``.
    Such a task must present the COMPLETE profile set — a stripped task
    fails instead of silently downgrading to the historical
    compatibility path (returned as ``None`` only for true legacy tasks).
    """
    present = [f for f in _PROFILE_FIELDS if task.get(f)]
    non_legacy = any(task.get(field) is not None
                     and task.get(field) != legacy
                     for field, legacy in _LEGACY_RECIPES.items())
    config_bound = any(
        (cfg.get("closed_loop") or {}).get("schedule_identity")
        for cfg in configs.values())
    if not present and not non_legacy and not config_bound:
        return None
    if len(present) != len(_PROFILE_FIELDS):
        missing = [f for f in _PROFILE_FIELDS if not task.get(f)]
        raise ValueError(
            f"new-schema task carries partial profile identity; missing "
            f"{missing}")
    for recipe_field, profile_field in (
            ("thermal_recipe", "thermal_profile"),
            ("schedule_recipe", "schedule_profile")):
        if not task.get(recipe_field):
            raise ValueError(f"new-schema task missing {recipe_field}")
    from .thermal_recipes import load_thermal_profile
    from .equipment import load_equipment_profile, effective_carriers
    from .schedule import load_schedule_profile, dr_event_list
    from .cohort import EngineeringPriors
    tprof = load_thermal_profile(task["thermal_profile"],
                                 task["thermal_profile_sha256"])
    eprof = load_equipment_profile(task["equipment_profile"],
                                   task["equipment_profile_sha256"])
    sprof = load_schedule_profile(task["schedule_profile"],
                                  task["schedule_profile_sha256"])
    # The frozen schedule defines windows, calendar and horizon; the task
    # and the arm configs must not re-declare different ones.
    if task.get("windows") != sprof["windows"]:
        raise ValueError("task metric windows differ from frozen schedule")
    # Schedule identity chain: each arm config must bind THIS frozen
    # schedule — a config that keeps a stale schedule_identity while the
    # task's schedule profile changed would reuse an incompatible warmup.
    want_si = {"recipe": sprof["schedule_recipe"],
               "profile_sha256": task["schedule_profile_sha256"]}
    for arm, cfg in configs.items():
        si = (cfg.get("closed_loop") or {}).get("schedule_identity")
        if si is None:
            raise ValueError(
                f"{arm}: config lacks the schedule_identity binding "
                "required by a new-schema task")
        if si.get("recipe") != want_si["recipe"] \
                or si.get("profile_sha256") != want_si["profile_sha256"]:
            raise ValueError(
                f"{arm}: schedule_identity {si!r} differs from the "
                f"frozen schedule profile {want_si!r}")
    for arm, cfg in configs.items():
        scenario = cfg["scenario"]
        if scenario.get("calendar_start") != sprof["calendar_start"]:
            raise ValueError(
                f"{arm}: calendar_start {scenario.get('calendar_start')!r} "
                f"differs from frozen schedule {sprof['calendar_start']!r}")
        if scenario.get("calendar_timezone") != sprof["timezone"]:
            raise ValueError(
                f"{arm}: timezone differs from frozen schedule")
        if set(str(h["household_id"])
               for h in scenario["households"]) != \
                set(map(str, task["household_ids"])):
            raise ValueError(
                f"{arm}: config household coverage differs from task")
    if (tprof["thermal_recipe"] != task["thermal_recipe"]
            or tprof["thermal_realization_id"] != task["thermal_realization_id"]):
        raise ValueError("task thermal identity differs from frozen profile")
    if eprof["equipment_recipe"] != task["equipment_recipe"]:
        raise ValueError("task equipment identity differs from frozen profile")
    if sprof["schedule_recipe"] != task["schedule_recipe"]:
        raise ValueError("task schedule identity differs from frozen profile")
    if set(tprof["households"]) != set(map(str, task["household_ids"])) \
            or set(eprof["households"]) != set(map(str, task["household_ids"])):
        raise ValueError("profile household coverage differs from task")
    eq_scenario = (task.get("scenario") or {}).get("equipment_scenario") or "observed"
    priors = EngineeringPriors()
    expected_events = dr_event_list(sprof)
    for arm, cfg in configs.items():
        scenario, wiring = cfg["scenario"], cfg["closed_loop"]
        if scenario["horizon_s"] != sprof["horizon_s"]:
            raise ValueError(f"{arm}: horizon differs from frozen schedule")
        actual_events = wiring.get("dr_events") or []
        wanted = expected_events if arm == "with_dr" else []
        if [dict(e) for e in actual_events] != wanted:
            raise ValueError(f"{arm}: event list differs from frozen schedule")
        for h in scenario["households"]:
            hid = h["household_id"]
            rec = tprof["households"].get(hid)
            for field in ("C_J_K", "UA_W_K", "heating_capacity_W", "building_id"):
                if h.get(field) != rec.get(field):
                    raise ValueError(
                        f"{arm}:{hid}:{field} differs from frozen thermal profile")
            expected = effective_carriers(
                eprof["households"][hid], eq_scenario, priors)
            actual = (wiring.get("household_overrides", {})
                      .get(hid, {}).get("carriers") or [])
            if actual != expected:
                raise ValueError(
                    f"{arm}:{hid}: carriers differ from frozen equipment profile")
    return dict(thermal=tprof, equipment=eprof, schedule=sprof)


def _csv_bool(value) -> bool:
    """Explicit CSV boolean parse — the literal string 'False' must never
    count as executed."""
    return str(value).strip().lower() in ("true", "1", "yes")


def _occupancy_at(arm_dir, times, household_ids):
    """Occupancy flags at the requested elapsed times, read from the
    retained observations. Times cover event starts AND each recorded
    apply/restore instant — occupancy at the actual apply time is a
    distinct physical fact, never inferred from the event start."""
    wanted = {int(t) for t in times}
    occupied = {}
    if not wanted:
        return occupied
    for obs in jsonlines(Path(arm_dir) / "trace" / "observations.jsonl"):
        t = int(obs["elapsed_s"])
        if t in wanted:
            for p in obs["persons"]:
                # Unobserved occupancy stays unknown: an explicit null
                # or a missing field records None rather than being
                # coerced to "not at home" (bool(None)) or silently
                # assumed at home (default True).
                presence = p.get("presence")
                occupied[(t, str(p["household_id"]))] = (
                    None if presence is None else bool(presence))
        if t > max(wanted):
            break
    return occupied


def _ledger_event_status(part):
    """One outcome label per household × event.

    Participation status (offered/accepted/declined/withdrawn/expired)
    is combined with control and restore states so the ledger records
    applied, superseded, zero-offer and never-applied acceptances
    distinctly instead of a bare 'accepted'."""
    if not part:
        return "no_session"
    status = part.get("status")
    if status in ("declined", "withdrawn", "expired"):
        return status
    if status == "offered":
        return "offered_undecided"
    if status == "accepted":
        control = part.get("control_state")
        restore = part.get("restore_state")
        if restore == "superseded":
            return "superseded"
        if restore == "applied":
            return "restored"
        if control == "applied":
            return "applied"
        if control == "zero_offer":
            return "zero_offer_accepted"
        if control == "no_control":
            return "accepted_no_control"
        if isinstance(control, str) and control.startswith("failed"):
            return "apply_failed"
        return "accepted_pending"
    return str(status or "no_session")


def _event_ledger(arm_dir, task, configs, checkpoints, profiles,
                  metrics=None):
    """Per-event participation/execution/restoration + full-cycle accounting.

    Every household × event row is preserved, including households that
    never responded — the ledger denominator is the frozen task cohort,
    not the set that produced protocol rows. CSV 'executed' fields are
    parsed as explicit booleans; False/rejected outcomes can never count
    as executed. Boundary temperatures and storage deltas are read from
    the per-window metrics rows when supplied.
    """
    import csv as _csv
    ledger = {"task_id": task["task_id"],
              "schema": "event_ledger_v2",
              "scenario_id": task.get("scenario_id", task["mode"]),
              "thermal_recipe": task.get("thermal_recipe"),
              "thermal_realization_id": task.get("thermal_realization_id"),
              "schedule_recipe": task.get("schedule_recipe"),
              "events": []}
    if task.get("ventilation_scenario"):
        ledger.update(
            ventilation_scenario_id=task["ventilation_scenario"]["id"],
            ventilation_profile_sha256=task["ventilation_profile_sha256"],
        )
    parts = (checkpoints.get("with_dr") or {}).get("dr_sessions", {}).get("parts", {})
    csv_path = Path(arm_dir) / "events.csv"
    if csv_path.exists():
        with csv_path.open(newline="", encoding="utf-8") as handle:
            event_rows = list(_csv.DictReader(handle))
    else:
        event_rows = []
    events = (profiles["schedule"]["events"] if profiles else
              [dict(event_id=e.get("event_id"), start_s=e.get("start_s"),
                    end_s=e.get("end_s"))
               for e in configs["with_dr"]["closed_loop"].get("dr_events", [])])
    scenario_households = ((configs.get("with_dr") or {}).get("scenario")
                           or {}).get("households") or []
    household_ids = [str(h["household_id"]) for h in scenario_households]
    if not household_ids:
        household_ids = [str(h) for h in task.get("household_ids") or []]
    if not household_ids:
        household_ids = sorted({str(r.get("household_id"))
                                for r in event_rows
                                if r.get("household_id")})
    occupancy_times = {int(e["start_s"]) for e in events}
    for r in event_rows:
        if r.get("reason") in ("dr_participation", "dr_revoke") \
                and r.get("elapsed_s") not in (None, ""):
            occupancy_times.add(int(r["elapsed_s"]))
    occupied_at = _occupancy_at(arm_dir, occupancy_times, household_ids) \
        if (Path(arm_dir)/"trace").exists() else {}
    c_by_h = {str(h.get("household_id")): h.get("C_J_K")
              for h in scenario_households}
    # Window metric rows keyed (household, window) for boundary temps.
    mrows = {}
    if metrics:
        for arm, rows in metrics.items():
            for r in rows:
                mrows[arm, str(r["household_id"]), r["window"]] = r
    window_of = {e["event_id"]: None for e in events}
    if profiles:
        for name, (a, b) in profiles["schedule"]["windows"].items():
            for e in events:
                if a == e["start_s"] and b == e["end_s"]:
                    window_of[e["event_id"]] = name
    event_list = list(events)
    for idx, spec in enumerate(event_list):
        ev_id = spec["event_id"]
        window_events = [r for r in event_rows if r.get("event_id") == ev_id]
        relevant_parts = {k: v for k, v in parts.items()
                          if v.get("event_id") == ev_id}
        win = window_of.get(ev_id)
        per_household = []
        for hid in household_ids:
            part = next((v for k, v in relevant_parts.items()
                         if str(v.get("household_id")) == hid), None)
            rows_h = [r for r in window_events
                      if str(r.get("household_id")) == hid]
            applied = [r for r in rows_h
                       if r.get("reason") == "dr_participation"]
            restores = [r for r in rows_h
                        if r.get("reason") == "dr_revoke"]
            log = (part or {}).get("log") or []
            record = {
                "household_id": hid,
                "person_id": (part or {}).get("person_id"),
                "session_status": (part or {}).get("status", "no_session"),
                # Terminal outcome label: combines participation status
                # with execution/restoration states so 'accepted but
                # never applied' and 'restored' stay distinguishable.
                "event_status": _ledger_event_status(part),
                "offered_s": (part or {}).get("first_seen_s"),
                "baseline_target_C": (part or {}).get("baseline_target_C"),
                "confirmed_target_C": (part or {}).get("confirmed_target_C"),
                "confirmed_delta_K": (part or {}).get("confirmed_delta_K"),
                "applied_target_C": (part or {}).get("applied_target_C"),
                "control_state": (part or {}).get("control_state"),
                "restore_state": (part or {}).get("restore_state"),
                "restored": (part or {}).get("restored"),
                "restore_attempts": (part or {}).get("restore_attempts", 0),
                "log": log,
                "accepted": any(
                    r.get("action") == "accept_dr"
                    and r.get("status") == "accepted" for r in rows_h),
                "declined": any(
                    r.get("action") == "decline_dr"
                    and r.get("status") == "accepted" for r in rows_h),
                "withdrawn": any(
                    r.get("action") == "withdraw_dr"
                    and r.get("status") == "accepted" for r in rows_h),
                "apply": [{"elapsed_s": int(r["elapsed_s"])
                           if r.get("elapsed_s") not in (None, "") else None,
                           "target_C": float(r["requested_value"])
                           if r.get("requested_value") else None,
                           "executed": _csv_bool(r.get("executed")),
                           "status": r.get("status"),
                           "outcome_reason": r.get("outcome_reason"),
                           # Occupancy at the actual apply instant — kept
                           # None when the observations cannot prove it.
                           "occupied": (occupied_at.get(
                               (int(r["elapsed_s"]), hid))
                               if r.get("elapsed_s") not in (None, "")
                               else None)}
                          for r in applied],
                "restore": [{"elapsed_s": int(r["elapsed_s"])
                             if r.get("elapsed_s") not in (None, "")
                             else None,
                             "executed": _csv_bool(r.get("executed")),
                             "status": r.get("status"),
                             "outcome_reason": r.get("outcome_reason"),
                             "occupied": (occupied_at.get(
                                 (int(r["elapsed_s"]), hid))
                                 if r.get("elapsed_s") not in (None, "")
                                 else None)}
                            for r in restores],
                "occupied_at_start": occupied_at.get(
                    (int(spec["start_s"]), hid)),
            }
            if win and metrics:
                dr = mrows.get(("with_dr", hid, win))
                nd = mrows.get(("no_dr", hid, win))
                record["temperature_start_C"] = (
                    dr or {}).get("window_start_temperature_C")
                record["temperature_end_C"] = (
                    dr or {}).get("window_end_temperature_C")
                record["within_window_storage_delta_kWh"] = (
                    dr or {}).get("storage_delta_kWh")
                if dr and nd:
                    record["paired_temperature_start_C"] = nd.get(
                        "window_start_temperature_C")
                    record["paired_temperature_end_C"] = nd.get(
                        "window_end_temperature_C")
                    record["paired_within_window_storage_delta_kWh"] = \
                        nd.get("storage_delta_kWh")
                    # C × paired temperature difference: stored-heat
                    # offset between the arms at this event's
                    # boundaries (kWh thermal).
                    c = c_by_h.get(hid)
                    if c is not None:
                        for label, dkey, nkey in (
                                ("start", "window_start_temperature_C",
                                 "window_start_temperature_C"),
                                ("end", "window_end_temperature_C",
                                 "window_end_temperature_C")):
                            dv, nv = dr.get(dkey), nd.get(nkey)
                            if dv is not None and nv is not None:
                                record[f"paired_storage_difference_"
                                       f"{label}_kWh"] = (
                                    c * (float(dv) - float(nv)) / 3.6e6)
            per_household.append(record)
        # Next-event-start temperatures: the paired arm temperatures at
        # the following event's start boundary. For the last event the
        # final temperatures are the post-recovery window end instead.
        next_spec = (event_list[idx + 1] if idx + 1 < len(event_list)
                     else None)
        next_win = window_of.get(next_spec["event_id"]) if next_spec \
            else None
        next_start = next_spec["start_s"] if next_spec else None
        tail_win = (next((n for n in (profiles["schedule"]["windows"] if
                                      profiles else {})
                         if n == "post_recovery"), None)
                    or ("recovery" if profiles and "recovery" in
                        profiles["schedule"]["windows"] else None))
        for record in per_household:
            hid = record["household_id"]
            record["temperature_next_event_start_C"] = None
            record["paired_temperature_next_event_start_C"] = None
            record["paired_storage_difference_next_start_kWh"] = None
            record["temperature_final_C"] = None
            record["paired_temperature_final_C"] = None
            record["paired_storage_difference_final_kWh"] = None
            if not metrics:
                continue
            c = c_by_h.get(hid)
            if next_win:
                dn = mrows.get(("with_dr", hid, next_win)) or {}
                nn = mrows.get(("no_dr", hid, next_win)) or {}
                record["temperature_next_event_start_C"] = dn.get(
                    "window_start_temperature_C")
                record["paired_temperature_next_event_start_C"] = nn.get(
                    "window_start_temperature_C")
                dv, nv = (dn.get("window_start_temperature_C"),
                          nn.get("window_start_temperature_C"))
                if c is not None and dv is not None and nv is not None:
                    record["paired_storage_difference_next_start_kWh"] = (
                        c * (float(dv) - float(nv)) / 3.6e6)
            elif tail_win:
                dn = mrows.get(("with_dr", hid, tail_win)) or {}
                nn = mrows.get(("no_dr", hid, tail_win)) or {}
                record["temperature_final_C"] = dn.get(
                    "window_end_temperature_C")
                record["paired_temperature_final_C"] = nn.get(
                    "window_end_temperature_C")
                dv, nv = (dn.get("window_end_temperature_C"),
                          nn.get("window_end_temperature_C"))
                if c is not None and dv is not None and nv is not None:
                    record["paired_storage_difference_final_kWh"] = (
                        c * (float(dv) - float(nv)) / 3.6e6)
        ledger["events"].append({
            "event_id": ev_id, "start_s": spec["start_s"],
            "end_s": spec["end_s"],
            "occurrence_date": spec.get("occurrence_date"),
            "next_event_start_s": next_start,
            "window": win,
            "denominator_households": len(household_ids),
            "offer_actions": [
                {"request_id": r.get("request_id"), "action": r.get("action"),
                 "household_id": r.get("household_id"), "status": r.get("status"),
                 "executed": _csv_bool(r.get("executed")),
                 "reason": r.get("reason")}
                for r in window_events],
            "accepted": sum(1 for r in window_events
                            if r.get("action") == "accept_dr" and r.get("status") == "accepted"),
            "declined": sum(1 for r in window_events
                            if r.get("action") == "decline_dr" and r.get("status") == "accepted"),
            "withdrawn": sum(1 for r in window_events
                             if r.get("action") == "withdraw_dr" and r.get("status") == "accepted"),
            "apply_executed": sum(1 for r in window_events
                                  if r.get("reason") == "dr_participation" and _csv_bool(r.get("executed"))),
            "restore_executed": sum(1 for r in window_events
                                    if r.get("reason") == "dr_revoke" and _csv_bool(r.get("executed"))),
            "restore_rejected": sum(1 for r in window_events
                                    if r.get("reason") == "dr_revoke" and not _csv_bool(r.get("executed"))),
            "households": per_household,
            "session_parts": [
                {"part": k, "status": v.get("status"),
                 "control_state": v.get("control_state"),
                 "restore_state": v.get("restore_state")}
                for k, v in sorted(relevant_parts.items())],
        })
    return ledger


def run_pair(task, *, base_dir=None):
    unhashed = {k:v for k,v in task.items() if k != "task_sha256"}
    if hashlib.sha256(json.dumps(unhashed, sort_keys=True).encode()).hexdigest() != task["task_sha256"]:
        raise ValueError("frozen task fingerprint changed")
    task = _resolve_task(task, base_dir)
    for arm in ("no_dr", "with_dr"):
        if sha256(task[f"{arm}_config"]) != task[f"{arm}_sha256"]:
            raise ValueError(f"frozen {arm} config changed")
    root = Path(task["output_dir"])
    root.mkdir(parents=True, exist_ok=True)
    done = root / "pair_result.json"
    if done.exists():
        old = json.loads(done.read_text())
        if old.get("task_sha256") != task["task_sha256"]:
            raise ValueError("completed task fingerprint changed")
        if old.get("status") == "completed":
            return old
    attempt = 1
    while (root / f"attempt_{attempt:02d}").exists():
        attempt += 1
    work = root / f"attempt_{attempt:02d}"
    work.mkdir()
    started = time.perf_counter()
    result = dict(task_id=task["task_id"], task_sha256=task["task_sha256"],
                  scenario_id=task.get("scenario_id", task["mode"]),
                  mode=task["mode"], replicate_id=task["replicate_id"],
                  household_ids=task["household_ids"], attempt=attempt,
                  attempt_dir=str(work), status="running")
    if task.get("ventilation_scenario"):
        result["ventilation_scenario"] = task["ventilation_scenario"]
        result["ventilation_profile_sha256"] = task["ventilation_profile_sha256"]
    save_json(root / "pair_result.json", result)
    try:
        configs = {}
        for arm in ("no_dr", "with_dr"):
            path = Path(task[f"{arm}_config"])
            if sha256(path) != task[f"{arm}_sha256"]:
                raise ValueError(f"frozen config changed: {path}")
            configs[arm] = yaml.safe_load(path.read_text())
        no, dr = configs["no_dr"], configs["with_dr"]
        compare = copy.deepcopy(dr)
        compare["closed_loop"]["dr_events"] = []
        if no != compare:
            raise ValueError("paired configs differ beyond the DR event list")
        profiles = _verify_task_profiles(task, configs)
        vent.verify_task(task, configs, profiles["schedule"] if profiles else None)
        warm = _warmup_config(no, task)
        warm_s = warm["scenario"]["horizon_s"]
        (work / "warmup_config.yaml").write_text(yaml.safe_dump(warm, sort_keys=False))
        warm_dir = work / "warmup"
        tick_seconds = warm["scenario"]["decision_check_s"]
        common = dict(config_dir=Path(task["no_dr_config"]).parent,
                      repo_root=Path(task["repo_root"]))
        s0 = time.perf_counter()
        reuse = bool(task.get("shared_warmup"))
        if reuse:
            shared = task["shared_warmup"]
            # Declared identity fields that disagree reject outright; only
            # identity that cannot be proven at all (artefacts predating
            # the schedule_identity binding) falls back to a fresh warmup.
            if shared.get("scenario_id") not in (None, task.get("scenario_id", task["mode"])):
                raise ValueError("shared warmup scenario identity mismatch")
            # Joint-identity binding: a new-schema task may only reuse a
            # warmup that was produced under the same frozen thermal,
            # equipment and schedule profiles. Missing bindings reject.
            for field in ("thermal_profile_sha256",
                          "equipment_profile_sha256",
                          "schedule_profile_sha256"):
                if task.get(field) is not None:
                    if not shared.get(field):
                        raise ValueError(
                            f"shared warmup does not record "
                            f"{field}; cross-profile reuse is not provable")
                    if shared[field] != task[field]:
                        raise ValueError(
                            f"shared warmup {field} differs from the task's "
                            "frozen profile; cross-profile warmup reuse "
                            "rejected")
            for field in ("ventilation_scenario", "ventilation_profile_sha256"):
                if shared.get(field) != task.get(field):
                    raise ValueError("shared warmup ventilation identity mismatch")
            source = Path(shared["checkpoint"])
            if sha256(source) != shared["sha256"]:
                raise ValueError("shared warmup checkpoint changed")
            checkpoint = json.loads(source.read_text())
            if checkpoint["elapsed_s"] != warm_s or checkpoint["run_id"] != no["scenario"]["run_id"]:
                raise ValueError("shared warmup identity mismatch")
            if sha256(Path(shared["config"])) != shared["config_sha256"]:
                raise ValueError("shared warmup configuration changed")
        if reuse:
            relocation = shared.get("portable_weather")
            if relocation:
                from ..config import resolve_path
                weather_path = resolve_path(no["scenario"]["weather"]["epw_path"],
                                            common["config_dir"], common["repo_root"])
                if (Path(relocation["path"]).resolve() != weather_path.resolve()
                        or sha256(weather_path) != relocation["sha256"]
                        or checkpoint.get("weather") != relocation["original_identity"]
                        or checkpoint["weather"].get("sha256") != relocation["sha256"]):
                    raise ValueError("portable warmup weather identity mismatch")
                # The immutable exported checkpoint keeps its original identity.
                # Only this verified in-memory copy receives the relocated path;
                # the public runner still compares every weather identity field.
                checkpoint["weather"]["path"] = str(weather_path)
            warm_dir.mkdir()
            save_json(warm_dir / "checkpoint.json", checkpoint)
            shutil.copyfile(shared["config"], work / "warmup_config.yaml")
            # The checkpoint may only be reused when the recorded warmup
            # configuration carries the same effective physics and context —
            # identical run identity alone is not sufficient (v2 joint-identity
            # guard: changed C/H/P, carriers, profiles or inputs require a new
            # warmup even when run_id and a recomputed hash agree).
            source_warm = yaml.safe_load(Path(shared["config"]).read_text())
            # Signature, schedule identity and input content identity are
            # all bound inside _verify_warmup_compatible.
            _verify_warmup_compatible(
                source_warm, warm,
                warm_base=Path(shared["config"]).parent,
                eval_base=Path(task["no_dr_config"]).parent,
                repo_root=common["repo_root"])
            warm_status = dict(status="completed", energy_balance_violations=0, steps=0)
            result["warmup_reused_from"] = shared
        else:
            warm_status = asyncio.run(run_closed_loop(
                scenario=ScenarioConfig.model_validate(warm["scenario"]),
                wiring=warm["closed_loop"], run_dir=warm_dir, **common))
        if warm_status["status"] != "completed" or warm_status["energy_balance_violations"]:
            raise RuntimeError(f"warmup failed: {warm_status}")
        checkpoint_path = warm_dir / "checkpoint.json"
        checkpoint = json.loads(checkpoint_path.read_text())
        result["warmup_wall_s"] = time.perf_counter()-s0
        result["shared_checkpoint_sha256"] = sha256(checkpoint_path)
        result["shared_state_exact"] = True
        result["warmup_steps"] = warm_status["steps"]
        result["raw_trace_bytes"] = (0 if reuse else
            retain_trace(warm_dir, full=task.get("retain_full", False), metrics_processed=False))
        metrics = {}
        for arm, cfg in configs.items():
            arm_dir = work / arm
            s0 = time.perf_counter()
            status = asyncio.run(run_closed_loop(
                scenario=ScenarioConfig.model_validate(cfg["scenario"]),
                wiring=cfg["closed_loop"], run_dir=arm_dir,
                resume_state=copy.deepcopy(checkpoint), **common))
            result[f"{arm}_wall_s"] = time.perf_counter()-s0
            if status["status"] != "completed" or status["energy_balance_violations"]:
                raise RuntimeError(f"{arm} failed: {status}")
            eq_avail = {hid: (ov or {}).get("equipment") for hid, ov in
                        cfg["closed_loop"].get(
                            "household_overrides", {}).items()}
            metrics[arm] = extract_run(arm_dir, cfg["scenario"], task["windows"],
                                       initial_checkpoint=checkpoint,
                                       equipment_availability=eq_avail)
            # The DR ledger still needs the raw observation channel.
            if arm == "no_dr":
                result["raw_trace_bytes"] += retain_trace(arm_dir, full=task.get("retain_full", False))
            result[f"{arm}_steps"] = status["steps"]
        identity = {k: task.get(k) for k in
                    ("thermal_recipe", "thermal_realization_id",
                     "thermal_profile_sha256", "equipment_recipe",
                     "equipment_profile_sha256", "schedule_recipe",
                     "schedule_profile_sha256")
                    if task.get(k) is not None}
        identity["equipment_scenario"] = (task.get("scenario") or {}).get(
            "equipment_scenario") or "observed"
        if task.get("ventilation_scenario"):
            identity.update(ventilation_scenario_id=task["ventilation_scenario"]["id"],
                            ventilation_profile_sha256=task["ventilation_profile_sha256"])
        pairs = pair_metrics(metrics["no_dr"], metrics["with_dr"], metadata=dict(
            task_id=task["task_id"], scenario_id=task.get("scenario_id", task["mode"]),
            mode=task["mode"],
            replicate_id=task["replicate_id"], variant=task.get("variant", "main"),
            **identity))
        # Mechanical paired invariants before promotion to the result table.
        for row in pairs:
            if abs(row["delta_non_hvac_kWh"]) > 1e-10:
                raise ValueError("exogenous replay energy differs across arms")
            if row["window"] == "pre_event" and any(
                    abs(row[f"delta_{key}"]) > 1e-10 for key in
                    ("thermal_kWh", "occupied_degree_hours", "mean_temperature_C")):
                raise ValueError("paired trajectories diverged before event")
        write_csv(root / "paired_metrics.csv", pairs)
        checkpoints = {a: json.loads((work/a/"checkpoint.json").read_text()) for a in configs}
        recovery = []
        for h in no["scenario"]["households"]:
            hid = h["household_id"]
            states = {a: c["thermal_backend"]["state"]["households"][hid]
                      for a, c in checkpoints.items()}
            # Backend checkpoint serialization has lower-case physical names.
            delta = states["with_dr"]["t_air_C"]-states["no_dr"]["t_air_C"]
            recovery.append(dict(household_id=hid, delta_temperature_C=delta,
                                 residual_storage_kWh=h["C_J_K"]*delta/3.6e6,
                                 recovery_censored=abs(delta) > 0.1))
        save_json(root / "recovery_endpoints.json", recovery)
        ledger = _event_ledger(work / "with_dr", task, configs, checkpoints,
                               profiles, metrics=metrics)
        # Full-cycle check: non-overlapping partitions must sum exactly to
        # the whole-evaluation energy and comfort integrals, PER ARM — a
        # cross-arm sum can hide single-arm bookkeeping errors. End-of-
        # period stored-energy difference lives in recovery_endpoints.json.
        partition = (profiles["schedule"]["partitions"] if profiles else
                     [w for w in task["windows"] if w not in ("evaluation",)]
                     if task.get("schedule_recipe") != "legacy_single_evening_v1"
                     else ["pre_event", "event", "recovery"])
        closure_keys = ("thermal_kWh", "hvac_unknown_kWh",
                        "occupied_cold_degree_hours",
                        "occupied_degree_hours")
        # These keys are null when final energy is unavailable — close them
        # only on availability consistency plus a numeric sum when present.
        nullable_keys = ("hvac_final_known_kWh", "hvac_final_kWh")
        for arm_key, rows in metrics.items():
            arm = "dr" if arm_key == "with_dr" else "no_dr"
            for hid in task["household_ids"]:
                part_rows = [r for r in rows
                             if r["household_id"] == str(hid)
                             and r["window"] in partition]
                eval_row = next(r for r in rows
                                if r["household_id"] == str(hid)
                                and r["window"] == "evaluation")
                for key in closure_keys:
                    summed = sum(r[key] for r in part_rows)
                    if abs(summed - eval_row[key]) > 1e-8:
                        raise ValueError(
                            f"{arm}:{hid}:{key}: window partition does not "
                            "close")
                for key in nullable_keys:
                    if eval_row[key] is None:
                        if any(r[key] is not None for r in part_rows):
                            raise ValueError(
                                f"{arm}:{hid}: final energy availability "
                                "inconsistent across windows")
                    else:
                        summed = sum(r[key] for r in part_rows)
                        if abs(summed - eval_row[key]) > 1e-8:
                            raise ValueError(
                                f"{arm}:{hid}:{key}: window partition "
                                "does not close")
        ledger["full_cycle_check"] = dict(partition=partition,
                                          arms=("no_dr", "dr"),
                                          keys=list(closure_keys)
                                          + list(nullable_keys),
                                          status="closed")
        save_json(root / "event_ledger.json", ledger)
        result["raw_trace_bytes"] += retain_trace(work / "with_dr", full=task.get("retain_full", False))
        result["event_ledger"] = str(root / "event_ledger.json")
        result.update(status="completed", paired_rows=len(pairs),
                      elapsed_wall_s=time.perf_counter()-started,
                      household_steps=len(task["household_ids"])*sum(result[k] for k in
                         ("warmup_steps", "no_dr_steps", "with_dr_steps")),
                      pair_metrics=str(root/"paired_metrics.csv"))
    except Exception:
        result.update(status="failed", error=traceback.format_exc(),
                      elapsed_wall_s=time.perf_counter()-started)
    result["retained_bytes"] = sum(p.stat().st_size for p in work.rglob("*") if p.is_file())
    save_json(done, result)
    return result


def run_matrix(matrix_path, workers=2):
    matrix_path = Path(matrix_path)
    matrix = json.loads(matrix_path.read_text())
    # Check the code actually imported, allowing exact reproduction from the
    # captured source_snapshot via PYTHONPATH after the worktree moves on.
    repo = Path(__file__).resolve().parents[3]
    for relative, digest in matrix["source_hashes"].items():
        if sha256(repo/relative) != digest:
            raise ValueError(f"study source changed since freeze: {relative}; use frozen source snapshot")
    for path, digest in matrix["input_hashes"].items():
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = matrix_path.parent / candidate
        if sha256(candidate) != digest:
            raise ValueError(f"study input changed since freeze: {path}")
    vent.verify_matrix(matrix, matrix_path.parent.resolve())
    tasks = matrix["tasks"]
    results = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_pair, t, base_dir=matrix_path.parent): t["task_id"] for t in tasks}
        for future in as_completed(futures):
            r = future.result()
            results.append(r)
            print(json.dumps({k:r[k] for k in ("task_id", "status", "elapsed_wall_s")}), flush=True)
            save_json(matrix_path.parent / "batch_status.json", results)
    import csv
    combined = []
    for r in results:
        if r["status"] == "completed":
            with open(r["pair_metrics"], newline="") as f:
                combined.extend(csv.DictReader(f))
    write_csv(matrix_path.parent / "paired_metrics.csv", combined)
    return 0 if all(r["status"] == "completed" for r in results) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 8:
        parser.error("workers must lie between 1 and 8")
    # This workflow has no API path; keys also cleared in child processes.
    for name in ("RCP_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        os.environ[name] = ""
    return run_matrix(args.matrix, args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
