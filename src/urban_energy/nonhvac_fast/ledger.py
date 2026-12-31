"""Wet-cycle scheduling, energy accounting and the regional study adapter."""
from datetime import datetime, timedelta, timezone
from math import ceil, isclose

import numpy as np

from .behavior import WET
from .events import WetJob
from .params import ApplianceParameters

CYCLE = np.dtype([("household", "i4"), ("cycle_id", "i4"), ("channel", "i1"),
                  ("day", "i4"), ("requested_start", "i4"), ("earliest_possible_start", "i4"),
                  ("start", "i4"), ("end", "i4"), ("predecessor_cycle_id", "i4"),
                  ("kwh", "f8"), ("full_cycle_kwh", "f8"), ("touches_day_boundary", "?"),
                  ("cross_midnight_tail_restored", "?"), ("duration_slots", "i4")])


def obligation_balance(cycles, *, cancelled=None, elapsed_s=None, wet_w=None):
    """Partition obligations at the horizon or an arbitrary replay boundary.

    For a prefix, use the delivered W from Traces.wet_w, including fractional
    15-minute cells. A request becomes visible at its requested start.
    """
    if elapsed_s is not None:
        if wet_w is None or not 0 <= elapsed_s <= wet_w.shape[1] * 900:
            raise ValueError("a boundary audit requires the corresponding wet power trace")
        cycles = cycles[cycles["requested_start"] * 900 <= elapsed_s]
    cancelled = cancelled or {}  # (household, cycle_id) -> explicit reason
    counts = {"requested": len(cycles), "completed": 0, "running": 0, "pending": 0, "cancelled": 0}
    full = delivered = remaining = cancelled_kwh = 0.0
    for row in cycles:
        key = (int(row["household"]), int(row["cycle_id"]))
        energy, used = float(row["full_cycle_kwh"]), float(row["kwh"])
        start = int(row["start"])
        pending = start < 0
        running = not pending and row["end"] - start < row["duration_slots"]
        if elapsed_s is not None:
            pending = pending or elapsed_s < start * 900
            running = not pending and elapsed_s < (start + int(row["duration_slots"])) * 900
            if pending:
                used = 0.0
            elif running:
                slot, seconds = divmod(elapsed_s, 900)
                power = wet_w[key[0], :, row["channel"]]
                used = float(power[start:int(slot)].sum(dtype=float)) / 4000
                if seconds:
                    used += float(power[int(slot)]) * seconds / 3.6e6
        full += energy
        delivered += used
        if key in cancelled:
            if not pending or not cancelled[key]:
                raise ValueError("cancellation requires a pending obligation and reason")
            counts["cancelled"] += 1
            cancelled_kwh += energy
        elif pending:
            counts["pending"] += 1
            remaining += energy
        elif running:
            counts["running"] += 1
            remaining += energy - used
        else:
            counts["completed"] += 1
        if not 0 <= used <= energy or (row["start"] < 0 and used):
            raise ValueError("invalid delivered cycle energy")
    if counts["cancelled"] != len(cancelled):
        raise ValueError("unknown cancelled obligation")
    if (counts["requested"] != sum(counts[k] for k in ("completed", "running", "pending", "cancelled"))
            or not isclose(full, delivered + remaining + cancelled_kwh, abs_tol=1e-10)):
        raise ValueError("wet obligations were not conserved")
    return dict(counts, sampled_kwh=full, delivered_kwh=delivered,
                remaining_kwh=remaining, cancelled_kwh=cancelled_kwh)


def schedule(household, awake, jobs, p, dtype, *, carry=None):
    """Reserve whole cycles in day/channel order. start=-1 means unstarted."""
    total = awake.size
    wet = np.zeros((total, 5), dtype=dtype)
    # O(1) lookup of the next occupied, awake interval (total is the sentinel).
    following = np.minimum.accumulate(np.where(awake.ravel(), np.arange(total), total)[::-1])[::-1]
    reserved = [0]*5
    ledger = []
    remaining_kwh = 0.0
    transfer = ceil(p.DRYER_TRANSFER_DELAY_MINUTES/15)
    for day, daily in enumerate(jobs):
        parent = {}
        unplaced = set()
        for job in daily:
            if isinstance(job, WetJob):
                channel, slot, watts = job.channel, job.slot, job.watts
                if watts is None:
                    raise ValueError("wet obligation lacks its sampled program")
                request = job.requested_slot if slot is None else slot
            else:
                channel, slot, watts = job
                request = slot
            serial = len(ledger)
            requested = day*96 + request
            earliest = max(reserved[channel], requested)
            predecessor = -1
            if channel in (2, 4) and channel-1 in parent:
                predecessor = parent[channel-1]
                earliest = max(earliest, reserved[channel-1]+transfer)
            if channel in (1, 3):
                parent[channel] = serial
            # No placement is a pending obligation, not an implicit reservation
            # of every subsequent day. A dryer cannot outrun a pending washer.
            blocked = slot is None or predecessor in unplaced
            start = int(following[earliest]) if not blocked and earliest < total else total
            end = start+len(watts)
            if not blocked:
                reserved[channel] = max(start, earliest)+len(watts)
            stop = min(total, end)
            watts = np.asarray(watts, dtype=dtype)
            full = float(watts.sum(dtype=float)/4000)
            if start == total:
                unplaced.add(serial)
                start = stop = -1
                kwh = 0.
            else:
                dest = wet[start:stop, channel]
                dest[:] = watts[:stop-start]
                kwh = float(dest.sum(dtype=float)/4000)
            if end > total:
                tail = watts[stop-start:]
                remaining_kwh += float(tail.sum(dtype=float)/4000)
                if carry is not None:
                    carry.append({
                        "cycle_id": serial, "channel": channel, "predecessor_cycle_id": predecessor,
                        "requested_start": requested, "start": start,
                        "minutes": job.minutes if isinstance(job, WetJob) else len(watts) * 15,
                        "remaining_w": tail.tolist(),
                    })
            ledger.append((household, serial, channel, day+1, requested, earliest, start, stop, predecessor,
                           kwh, full, end > total, start >= 0 and (start//96 > day or (end-1)//96 != start//96),
                           len(watts)))
    cycles = np.array(ledger, dtype=CYCLE)
    delivered = float(wet.sum(dtype=float)/4000)
    if (len(cycles) != sum(map(len, jobs))
            or not isclose(float(cycles["kwh"].sum()), delivered, abs_tol=1e-10)
            or not isclose(float(cycles["full_cycle_kwh"].sum()), delivered + remaining_kwh, abs_tol=1e-10)):
        raise ValueError("wet requests or metered energy lost during placement")
    return wet, cycles


def assemble_days(household_id, times, daily, params=None, *, include_unplaced=False):
    """Exact placement replay by default. Include all sampled requests for an obligation audit."""

    p = params or ApplianceParameters.default()
    histories, raw, jobs = zip(*daily)
    if include_unplaced:
        jobs = [getattr(day, "obligations", day) for day in jobs]
    history = np.concatenate(histories)
    if len(times) != len(history)+1:
        raise ValueError("Expected one end timestamp")
    carry = []
    wet, ledger = schedule(0, history[:, 1] > history[:, 2], jobs, p, float, carry=carry)
    tails = {r["cycle_id"]: r["remaining_w"] for r in carry}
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
            item = dict(row, earliest_possible_start=int(r["earliest_possible_start"]))
            if include_unplaced:
                item["remaining_w"] = tails[serial]
            boundary.append(item)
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
    from urban_energy.study.regional_480 import WET_DEVICES, Cycle, ProfilePool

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
