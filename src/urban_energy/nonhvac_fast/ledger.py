"""Wet-cycle scheduling, energy accounting and the regional study adapter."""
from datetime import datetime, timedelta, timezone
from math import ceil

import numpy as np

from .behavior import WET
from .params import ApplianceParameters

CYCLE = np.dtype([("household", "i4"), ("cycle_id", "i4"), ("channel", "i1"),
                  ("day", "i4"), ("requested_start", "i4"), ("earliest_possible_start", "i4"),
                  ("start", "i4"), ("end", "i4"), ("predecessor_cycle_id", "i4"),
                  ("kwh", "f8"), ("full_cycle_kwh", "f8"), ("touches_day_boundary", "?"),
                  ("cross_midnight_tail_restored", "?")])


def schedule(household, awake, jobs, p, dtype):
    """Reserve whole cycles in day/channel order. start=-1 means unstarted."""
    total = awake.size
    wet = np.zeros((total, 5), dtype=dtype)
    # O(1) lookup of the next occupied, awake interval (total is the sentinel).
    following = np.minimum.accumulate(np.where(awake.ravel(), np.arange(total), total)[::-1])[::-1]
    reserved = [0]*5
    ledger = []
    transfer = ceil(p.DRYER_TRANSFER_DELAY_MINUTES/15)
    for day, daily in enumerate(jobs):
        parent = {}
        for channel, slot, watts in daily:
            serial = len(ledger)
            requested = day*96 + slot
            earliest = max(reserved[channel], requested)
            predecessor = -1
            if channel in (2, 4) and channel-1 in parent:
                predecessor = parent[channel-1]
                earliest = max(earliest, reserved[channel-1]+transfer)
            if channel in (1, 3):
                parent[channel] = serial
            start = int(following[earliest]) if earliest < total else total
            end = start+len(watts)
            reserved[channel] = max(start, earliest)+len(watts)
            stop = min(total, end)
            full = float(watts.sum()/4000)
            if start == total:
                start = stop = -1
                kwh = 0.
            else:
                dest = wet[start:stop, channel]
                dest[:] = watts[:stop-start]
                kwh = float(dest.sum(dtype=float)/4000)
                if end == stop:
                    full = kwh
            ledger.append((household, serial, channel, day+1, requested, earliest, start, stop, predecessor,
                           kwh, full, end > total, start >= 0 and (start//96 > day or (end-1)//96 != start//96)))
    return wet, np.array(ledger, dtype=CYCLE)


def assemble_days(household_id, times, daily, params=None):
    """Float64 wrapper-compatible output, including both kinds of horizon spill."""
    p = params or ApplianceParameters.default()
    histories, raw, jobs = zip(*daily)
    history = np.concatenate(histories)
    if len(times) != len(history)+1:
        raise ValueError("Expected one end timestamp")
    wet, ledger = schedule(0, history[:, 1] > history[:, 2], jobs, p, float)
    meter = history[:, 0]+(wet[:, :3]-np.concatenate(raw)[:, :3]).sum(axis=1)
    private = wet[:, :3].sum(axis=1)
    gain = (meter-private)*p.base_sensible_fraction + private*p.wet_sensible_fraction
    rows, boundary = [], []
    for r in ledger:
        start, end, channel = map(int, (r["start"], r["end"], r["channel"]))
        serial = int(r["cycle_id"])
        pred = int(r["predecessor_cycle_id"])
        row = dict(household_id=household_id, cycle_id=serial, appliance=WET[channel],
                   requested_start=int(r["requested_start"]), full_cycle_kwh=float(r["full_cycle_kwh"]),
                   predecessor_cycle_id=None if pred < 0 else pred)
        if start < 0:
            boundary.append(dict(row, earliest_possible_start=int(r["earliest_possible_start"])))
        else:
            row.update(id=serial, cycle_id=str(serial), channel=channel, day=int(r["day"]),
                       meter="household" if channel < 3 else "shared_laundry",
                       start=start, end=end, start_time=times[start].isoformat(), end_time=times[end].isoformat(),
                       baseline_queue_delay_steps=start-row["requested_start"], kwh=float(r["kwh"]),
                       touches_day_boundary=bool(r["touches_day_boundary"]),
                       cross_midnight_tail_restored=bool(r["cross_midnight_tail_restored"]))
            rows.append(row)
    return np.column_stack((meter, wet[:, 3:].sum(axis=1), gain, np.zeros(len(wet)), history[:, 1:])), wet, rows, boundary


def to_regional_profile_pool(result, evaluation_first=14*96, repeat=0):
    from urban_energy.study.regional_480 import ProfilePool, Cycle, WET_DEVICES

    if WET_DEVICES != WET[:3]:
        raise ValueError("Regional channel ordering changed")
    # Float64 is required by schedule_week's absolute watt conservation check.
    trace = result.wet_w[:, :, :3].astype(float)
    jobs, clusters, overrides = [], [], []
    cuts = np.searchsorted(result.cycles["household"], np.arange(len(trace)+1))
    for i, hid in enumerate(result.ids):
        meta = result.metadata[hid]
        clusters.append(meta["gmm_cluster"])
        overrides.append(meta.get("weekday_cluster_override"))
        rows = result.cycles[cuts[i]:cuts[i+1]]
        rows = rows[(rows["channel"] < 3) & (rows["start"] >= 0)]
        linked = {r["predecessor_cycle_id"]: r for r in rows if r["predecessor_cycle_id"] >= 0}
        eligible = []
        ledger = np.zeros_like(trace[i])
        for row in rows:
            c, s, e = map(int, (row["channel"], row["start"], row["end"]))
            watts = trace[i, s:e, c]
            ledger[s:e, c] += watts
            if abs(watts.sum()/4000-row["kwh"]) > 1e-9:
                raise ValueError("Wet energy differs from ledger")
            if (row["touches_day_boundary"] or row["predecessor_cycle_id"] >= 0
                    or (meta["fixed_laundry"] and c != 0)):
                continue
            group = (Cycle(c, s, e),)
            child = linked.get(row["cycle_id"])
            if child is not None:
                if child["touches_day_boundary"]:
                    continue
                if c != 1 or child["channel"] != 2 or child["start"] < e:
                    raise ValueError("Invalid laundry pair")
                group += (Cycle(2, int(child["start"]), int(child["end"])),)
            eligible.append(group)
        if not np.allclose(ledger, trace[i], rtol=0, atol=1e-6):
            raise ValueError("Private wet trace differs from ledger")
        jobs.append(tuple(sorted(eligible, key=lambda g: g[0].start)))
    start = datetime.fromisoformat(result.start_date).replace(tzinfo=timezone(timedelta(hours=1)))
    return ProfilePool(tuple((repeat, hid) for hid in result.ids), result.private_meter_w, result.private_gain_w,
                       result.occupancy, result.sleeping, trace, tuple(jobs), start, evaluation_first,
                       tuple(clusters), tuple(overrides))
