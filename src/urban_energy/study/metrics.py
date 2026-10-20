"""Windowed metrics from full-resolution shared-runner evidence.

Energy fields are interval energies; comfort fields are cumulative and are
differenced at exact window boundaries. Display downsampling happens later.
"""
from __future__ import annotations

import csv
import gzip
import json
from collections import defaultdict
from itertools import zip_longest
from pathlib import Path

CARRIERS = ("electricity", "gas", "oil", "district", "biomass", "other", "unknown")
COMFORT = ("occupied_cold_degree_hours", "occupied_hot_degree_hours",
           "occupied_degree_hours", "uncomfortable_occupied_s")


def jsonlines(path):
    path = Path(path)
    if not path.exists() and Path(str(path)+".gz").exists():
        path = Path(str(path)+".gz")
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def write_csv(path, rows):
    rows = list(rows)
    if not rows:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "wt", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


# Metered final-energy channels only. 'other' is an accounting-
# equivalent channel (unmetered delivered heat — e.g. solar thermal or
# undetermined others) and 'unknown' is the thermal-only equivalent;
# neither may enter known final-energy totals.
KNOWN_CARRIERS = tuple(c for c in CARRIERS if c not in ("unknown", "other"))


def extract_run(run_dir, scenario, windows, *, initial_checkpoint=None,
                display_stride=1, equipment_availability=None):
    """Return one row per household/window; retain an all-step compact series.

    ``windows`` maps name -> (start_s, end_s). Every edge must coincide with
    a completed interval. Windows may overlap. Summary never uses the display
    series and is therefore invariant to ``display_stride``.

    ``equipment_availability`` (optional) maps household_id ->
    {final_energy_available, unavailable_reason, ...}. Households whose
    final energy is unavailable report ``hvac_final_kWh`` as null with a
    concrete reason; the unknown-carrier equivalent stays diagnostic only
    (``hvac_unknown_kWh``) and never enters ``hvac_final_known_kWh``.
    Without the map the legacy behaviour is kept: the equivalent is the
    best available accounting and counts toward the total.
    """
    if display_stride < 1:
        raise ValueError("display_stride must be positive")
    if any(not isinstance(t, int) for w in windows.values() for t in w):
        raise ValueError("window boundaries must be integer seconds")
    if any(a < 0 or a >= b for a, b in windows.values()):
        raise ValueError("window must satisfy 0 <= start < end")
    run_dir = Path(run_dir)
    persons = scenario["persons"]
    p_by_h = {p["household_id"]: p for p in persons}
    if len(p_by_h) != len(persons):
        raise ValueError("study metrics require one representative per household")
    availability = {}
    for h in scenario["households"]:
        hid = h["household_id"]
        evidence = (equipment_availability or {}).get(hid) or {}
        if "final_energy_available" in evidence:
            availability[hid] = (bool(evidence["final_energy_available"]),
                                 evidence.get("unavailable_reason"))
        else:
            # No explicit equipment evidence (legacy runs, direct calls):
            # an unknown-only declared carrier can never support a final-
            # energy figure, so it is unavailable rather than silently
            # counted. Known carriers keep the historical behaviour.
            declared = [c.get("carrier") for c in h.get("carriers") or []
                        if isinstance(c, dict)]
            if not declared:
                declared = [h.get("heating_source")]
            if declared and all(c == "unknown" for c in declared):
                availability[hid] = (False, "carrier_unknown_unresolved")
            else:
                availability[hid] = (True, None)
    boundaries = {int(t) for w in windows.values() for t in w}
    comfort_at = {}
    temp_at: dict[int, dict[str, float]] = {}
    cp = initial_checkpoint or {}
    initial_t = int(cp.get("elapsed_s", 0))
    comfort_at[initial_t] = cp.get("comfort_map", {})
    cp_households = ((cp.get("thermal_backend") or {}).get("state") or {}).get(
        "households") or {}
    temp_at[initial_t] = {hid: float(v["t_air_C"]) for hid, v in
                          cp_households.items() if "t_air_C" in v}
    c_by_h = {h["household_id"]: h.get("C_J_K") for h in scenario["households"]}
    rows = {}
    for h in scenario["households"]:
        hid = h["household_id"]
        for name, (a, b) in windows.items():
            rows[hid, name] = dict(
                household_id=hid, window=name, start_s=a, end_s=b,
                duration_h=(b-a)/3600, thermal_kWh=0., non_hvac_kWh=0.,
                **{f"hvac_{c}_kWh": 0. for c in CARRIERS},
                occupied_h=0., capacity_limited_h=0.,
                min_temperature_C=float("inf"), max_temperature_C=-float("inf"),
                mean_temperature_C=0., peak_heat_kW=0., peak_hvac_electric_kW=0.,
                max_balance_residual_J=0., ordinary_requests=0,
                ordinary_applied=0, ordinary_rejected=0,
                dr_accepted=0, dr_declined=0, dr_withdrawn=0,
                dr_apply_executed=0, dr_apply_rejected=0,
                restore_executed=0, restore_rejected=0,
                window_start_temperature_C=None, window_end_temperature_C=None,
                storage_delta_kWh=None,
            )
    trace = run_dir / "trace"
    seen = defaultdict(set)
    series = []
    events = []
    traces = [jsonlines(trace / f"{n}.jsonl") for n in
              ("step_results", "feedback", "behavior_frames", "observations")]
    previous_end = initial_t
    for idx, group in enumerate(zip_longest(*traces)):
        if any(g is None for g in group):
            raise ValueError("trace channels have unequal lengths")
        step, feedback, frame, observation = group
        a, b, dt = step["elapsed_s"], step["interval_end_s"], step["dt_s"]
        if (b-a != dt or dt <= 0 or feedback["elapsed_s"] != b
                or frame["elapsed_s"] != a or observation["elapsed_s"] != a
                or a != previous_end):
            raise ValueError("trace interval identity mismatch")
        previous_end = b
        for edge in boundaries:
            if a < edge < b:
                raise ValueError(f"window edge {edge} falls inside interval {a}:{b}")
        if b in boundaries:
            comfort_at[b] = {p["person_id"]: p["comfort_state"] for p in feedback["persons"]}
            temp_at[b] = {h["household_id"]: h["temperature_end_C"]
                          for h in step["households"]}
        behavior = {h["household_id"]: h for h in frame["households"]}
        obs = {p["household_id"]: p for p in observation["persons"]}
        feed = {p["household_id"]: p for p in feedback["persons"]}
        requests = defaultdict(list)
        for out in feedback["action_outcomes"]:
            req = out.get("requested_action") or {}
            hid = req.get("household_id")
            if hid not in p_by_h:
                continue
            action = req.get("action_type")
            # Protocol outcomes have no device applied_action.
            executed = out.get("applied_action") is not None
            key = None
            if action in ("accept_dr", "decline_dr", "withdraw_dr"):
                if out["status"] == "accepted":
                    key = {"accept_dr": "dr_accepted", "decline_dr": "dr_declined",
                           "withdraw_dr": "dr_withdrawn"}[action]
            elif action == "request_local_setpoint":
                reason = req.get("reason_code")
                if req.get("policy_kind") == "dr_session":
                    prefix = "restore" if reason == "dr_revoke" else "dr_apply"
                    key = prefix + ("_executed" if executed else "_rejected")
                else:
                    key = "ordinary_applied" if executed else "ordinary_rejected"
                requests[hid].append(req.get("requested_value"))
            if action != "hold":
                events.append(dict(elapsed_s=a, household_id=hid,
                                   action=action, reason=req.get("reason_code"),
                                   requested_value=req.get("requested_value"),
                                   status=out["status"], outcome_reason=out.get("reason_code"),
                                   executed=executed, event_id=req.get("dr_event_id"),
                                   request_id=req.get("request_id")))
            if key:
                identity = (req.get("person_id"), req.get("dr_event_id")) if key.startswith("dr_") and action != "request_local_setpoint" else req.get("request_id")
                for name, (wa, wb) in windows.items():
                    row = rows[hid, name]
                    sk = (hid, name, key)
                    if wa <= a < wb and identity not in seen[sk]:
                        row[key] += 1
                        if key.startswith("ordinary_"):
                            row["ordinary_requests"] += 1
                        seen[sk].add(identity)
        for h in step["households"]:
            hid = h["household_id"]
            hb = behavior[hid]
            occupied = obs[hid].get("presence")
            if occupied is None:
                occupied = True  # same explicit conservative evaluator default
            for name, (wa, wb) in windows.items():
                if not wa <= a < b <= wb:
                    continue
                r = rows[hid, name]
                r["thermal_kWh"] += h["thermal_delivered_kWh"]
                r["non_hvac_kWh"] += h["non_hvac_electricity_kWh"]
                for c in CARRIERS:
                    r[f"hvac_{c}_kWh"] += h["hvac_final_energy_kWh"][c]
                r["occupied_h"] += dt/3600 * occupied
                r["capacity_limited_h"] += dt/3600 * h["capacity_limited"]
                r["mean_temperature_C"] += (h["temperature_start_C"]+h["temperature_end_C"])/2*dt
                r["min_temperature_C"] = min(r["min_temperature_C"], h["temperature_start_C"], h["temperature_end_C"])
                r["max_temperature_C"] = max(r["max_temperature_C"], h["temperature_start_C"], h["temperature_end_C"])
                r["peak_heat_kW"] = max(r["peak_heat_kW"], h["heating_delivered_W_avg"]/1000)
                r["peak_hvac_electric_kW"] = max(r["peak_hvac_electric_kW"], h["hvac_final_energy_kWh"]["electricity"]*3600/dt)
                r["max_balance_residual_J"] = max(r["max_balance_residual_J"], abs(h.get("energy_balance_residual_J") or 0))
            if idx % display_stride == 0:
                p = p_by_h[hid]
                ds = feed[hid].get("dr_event") or {}
                series.append(dict(
                    household_id=hid, elapsed_s=a, interval_end_s=b, dt_s=dt,
                    temperature_start_C=h["temperature_start_C"],
                    temperature_C=h["temperature_end_C"],
                    target_start_C=obs[hid]["requested_setpoint_C"],
                    target_C=step["next_state"]["households"][hid]["room_target_C"],
                    requested_target_C=requests[hid][-1] if requests[hid] else None,
                    comfort_low_C=p["comfort_low_C"], comfort_high_C=p["comfort_high_C"],
                    occupied=int(occupied), heat_kW=h["heating_delivered_W_avg"]/1000,
                    hvac_electric_kW=(None if not availability[hid][0]
                        else h["hvac_final_energy_kWh"]["electricity"]
                        * 3600 / dt),
                    non_hvac_kW=h["non_hvac_electricity_kWh"]*3600/dt,
                    capacity_limited=int(h["capacity_limited"]),
                    dr_status_at_end=ds.get("status"),
                    **{k: (feed[hid].get("comfort_state") or {}).get(k) for k in COMFORT},
                ))
    missing = boundaries - set(comfort_at)
    if missing:
        raise ValueError(f"missing comfort endpoints: {sorted(missing)}")
    for (hid, name), r in rows.items():
        a, b = windows[name]
        pid = p_by_h[hid]["person_id"]
        for endpoint in (a, b):
            if pid not in comfort_at[endpoint] and endpoint != 0:
                raise ValueError(f"missing comfort person {pid} at {endpoint}")
        for key in COMFORT:
            r[key] = (comfort_at[b].get(pid, {}).get(key) or 0.) - (comfort_at[a].get(pid, {}).get(key) or 0.)
        r["mean_temperature_C"] /= b-a
        r["hvac_final_known_kWh"] = sum(r[f"hvac_{c}_kWh"]
                                        for c in KNOWN_CARRIERS)
        avail, reason = availability[hid]
        r["hvac_final_available"] = avail
        if avail:
            r["hvac_final_kWh"] = (r["hvac_final_known_kWh"]
                                   + r["hvac_unknown_kWh"])
            r["hvac_final_unavailable_reason"] = None
        else:
            # Null, never zero: an unresolved/unmetered carrier means the
            # metered components, the known total and the electricity
            # peak are all unknown too — only the delivered-heat
            # equivalent (hvac_unknown_kWh / hvac_other_kWh) stays as a
            # diagnostic, never entering known totals.
            r["hvac_final_kWh"] = None
            r["hvac_final_known_kWh"] = None
            for c in KNOWN_CARRIERS:
                r[f"hvac_{c}_kWh"] = None
            r["peak_hvac_electric_kW"] = None
            r["hvac_final_unavailable_reason"] = reason
        start_t = temp_at.get(a, {}).get(hid)
        end_t = temp_at.get(b, {}).get(hid)
        r["window_start_temperature_C"] = start_t
        r["window_end_temperature_C"] = end_t
        c = c_by_h.get(hid)
        r["storage_delta_kWh"] = (c * (end_t - start_t) / 3.6e6
                                  if c and start_t is not None
                                  and end_t is not None else None)
    result = list(rows.values())
    write_csv(run_dir / "metrics.csv", result)
    write_csv(run_dir / "timeseries.csv.gz", series)
    write_csv(run_dir / "events.csv", events)
    return result


def pair_metrics(no_dr, with_dr, *, metadata=None):
    """Absolute arm levels plus paired differences (DR minus no DR)."""
    base = {(r["household_id"], r["window"]): r for r in no_dr}
    out = []
    keys = ["thermal_kWh", "hvac_final_kWh", "hvac_final_known_kWh",
            "non_hvac_kWh",
            *[f"hvac_{c}_kWh" for c in CARRIERS], *COMFORT,
            "ordinary_requests", "ordinary_applied", "capacity_limited_h",
            "mean_temperature_C", "storage_delta_kWh",
            "min_temperature_C", "max_temperature_C",
            "peak_heat_kW", "peak_hvac_electric_kW", "occupied_h",
            "window_start_temperature_C", "window_end_temperature_C"]
    for dr in with_dr:
        no = base[dr["household_id"], dr["window"]]
        row = dict(metadata or {}, household_id=dr["household_id"], window=dr["window"])
        for k in keys:
            row[f"no_dr_{k}"] = no[k]
            row[f"dr_{k}"] = dr[k]
            row[f"delta_{k}"] = (dr[k]-no[k]
                                 if dr[k] is not None and no[k] is not None
                                 else None)
        for k in ("dr_accepted", "dr_declined", "dr_withdrawn", "dr_apply_executed",
                  "dr_apply_rejected", "restore_executed", "restore_rejected"):
            row[k] = dr[k]
        # Per-arm availability fields — readers, union synthesis and the
        # report must never infer availability from null energy alone.
        for arm, src in (("no_dr", no), ("dr", dr)):
            row[f"{arm}_hvac_final_available"] = src.get(
                "hvac_final_available", True)
            row[f"{arm}_hvac_final_unavailable_reason"] = src.get(
                "hvac_final_unavailable_reason")
        # Legacy unprefixed duplicates (DR arm) for older readers.
        row["hvac_final_available"] = row["dr_hvac_final_available"]
        row["hvac_final_unavailable_reason"] = row[
            "dr_hvac_final_unavailable_reason"]
        out.append(row)
    return out
