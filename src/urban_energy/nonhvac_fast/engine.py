"""NumPy-only execution of a compiled population on a fixed 96-slot civil day."""
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path

import numpy as np

from .behavior import WET, hourly, jitter, occurrences, pick_blocks, stream, starts
from .compiler import THREADS, load_bundle
from .ledger import schedule
from .render import Home, render
from .params import ApplianceParameters


@dataclass
class Traces:
    ids: tuple
    start_date: str
    private_meter_w: np.ndarray
    private_gain_w: np.ndarray
    occupancy: np.ndarray
    sleeping: np.ndarray
    wet_w: np.ndarray
    cycles: np.ndarray
    metadata: dict

    @property
    def boundary_jobs(self):
        return self.cycles[self.cycles["start"] < 0]

    def write(self, path):
        folder = Path(path)
        folder.mkdir(parents=True, exist_ok=True)
        np.savez(folder / "traces.npz", **{k: v for k, v in vars(self).items() if k != "metadata"},
                 wet_channels=WET)
        (folder / "household_metadata.json").write_text(json.dumps(self.metadata, allow_nan=False))


def _weekend(occupied, weekdays, hid, seed, start):
    # Same block hash as study.weekend_scenario, on a fixed CET calendar.
    from urban_energy.study.thermal_recipes import draw_u64
    eligible = ~occupied[:, 36:68] & ~weekdays[:, None]
    epoch = datetime.fromisoformat(start).replace(tzinfo=timezone(timedelta(hours=1)))
    for d, slot in zip(*np.nonzero(starts(eligible))):
        stamp = epoch + timedelta(minutes=int(d*96+36+slot)*15)
        key = json.dumps(["weekend_daytime_presence_v1", seed, str(hid), stamp.astimezone(timezone.utc).isoformat()])
        if draw_u64(key) < .75:
            length = int(eligible[d, slot:].cumprod().sum())
            occupied[d, 36+slot:36+slot+length] = True


def _chunk(b, p, options, indices):
    start, days, seed, override, correction = options
    weekdays = (date.fromisoformat(start).weekday()+np.arange(days)) % 7 < 5
    occ, acts, clusters = hourly(b, indices, weekdays, seed, start, override)
    shape = len(indices), days*96
    meter, gain = np.empty(shape, "f4"), np.empty(shape, "f4")
    home, sleeping = np.empty(shape, bool), np.empty(shape, bool)
    wet = np.empty((*shape, 5), "f4")
    ledger, metadata = [], {}
    for j, i in enumerate(indices):
        hid = str(b["ids"][i])
        dwelling = Home(*(b[k][i] for k in ("members", "rooms", "house", "television_count",
                                             "desktop_and_laptop_count", "desktop_and_laptop_usage",
                                             "refrigerator_count")))
        occupied = jitter(occ[j], stream(seed, hid, start, "jitter"), p)
        if correction:
            _weekend(occupied, weekdays, hid, seed, start)
        sleep = acts[j, :, -1].repeat(4, axis=1)
        home[j], sleeping[j] = occupied.ravel(), (occupied & sleep).ravel()
        rng = stream(seed, hid, start, "appliances")
        app = occurrences(b, i, acts[j].transpose(1, 0, 2), clusters[j], rng, p)
        for name, enabled in (("vacuum", p.ENABLE_VACUUM), ("air_conditioner", p.ENABLE_AIR_CONDITIONER)):
            if enabled and b[p.APPLIANCE_SHORT_TO_COUNT[name]][i]:
                rate = p.USAGE_LEVEL_TO_DAILY_MEAN[b[p.APPLIANCE_SHORT_TO_USAGE[name]][i]]
                mask = occ[j] & ~acts[j, :, -1]
                app[name] = pick_blocks(mask, 1., rng.random(days) < rate, rng, False)
        extra = None
        if any((p.ENABLE_EXTRA_REFRIGERATORS, p.ENABLE_AIR_CONDITIONER,
                p.ENABLE_VACUUM, p.ENABLE_DAYTIME_MISC_LOAD)):
            extra = stream(seed, hid, start, "optional")
        load, jobs = render(dwelling, app, occupied, sleep, stream(seed, hid, start, "load"), p,
                            optional_rng=extra)
        wet[j], cycles = schedule(j, occupied & ~sleep, jobs, p, np.float32)
        ledger.append(cycles)
        private = wet[j, :, :3].sum(axis=1, dtype=float)
        meter[j] = load.ravel()+private
        gain[j] = load.ravel()*p.base_sensible_fraction + private*p.wet_sensible_fraction
        metadata[hid] = dict(gmm_cluster=int(b["native_cluster"][i]), weekday_cluster_override=override,
                             household_size=int(dwelling.members), building=str(b["building"][i]),
                             fixed_laundry=bool(b["fixed_time_use_washer_dryer"][i]),
                             shared_laundry=bool(b["washer_dryer_shared"][i]),
                             fixed={k: int(b[k][i]) for k in (*p.APPLIANCE_COUNT_COLS, *p.APPLIANCE_USAGE_COLS)},
                             probabilities=dict(zip(b["response_names"], b["response"][i])),
                             deadlines=dict(zip(WET, b["deadlines"][i].tolist())))
    if not np.isfinite(meter).all() or meter.min() < 0:
        raise ValueError("Invalid private load")
    return Traces(tuple(metadata), start, meter, gain, home, sleeping, wet, np.concatenate(ledger), metadata)


def _summary(t, b, indices):
    days = t.occupancy.shape[1]//96
    weekdays = (date.fromisoformat(t.start_date).weekday()+np.arange(days)) % 7 < 5
    home = t.occupancy.reshape(len(indices), days, 96)
    selected = slice(14*96, 21*96) if days >= 21 else slice(0, min(days, 7)*96)
    weights = b["weight"][indices]
    def weighted(w):
        return np.einsum("i,ij->j", w, t.private_meter_w[:, selected])
    rows = t.cycles
    active = rows["start"] >= 0
    return dict(meter=t.private_meter_w.sum(dtype=float)/4000, occupied=home.sum(),
                asleep=t.sleeping.sum(), weekday=home[:, weekdays].sum(), weekend=home[:, ~weekdays].sum(),
                weekday_daytime=home[:, weekdays, 36:68].sum(), weekend_daytime=home[:, ~weekdays, 36:68].sum(),
                wet=t.wet_w.sum(axis=(0, 1), dtype=float)/4000,
                counts=np.bincount(rows["channel"][active], minlength=5), pending=(~active).sum(),
                pending_kwh=rows["full_cycle_kwh"][~active].sum(),
                clipped_kwh=(rows["full_cycle_kwh"]-rows["kwh"])[active].sum(),
                winter=weighted(weights), apartment=weighted(weights*~b["house"][indices]),
                mfh=weighted(weights*b["mfh"][indices]))


def _metrics(sums, options, n):
    start, days, *_ = options
    work = int(((date.fromisoformat(start).weekday()+np.arange(days)) % 7 < 5).sum())
    def share(key, d, slots=96):
        return float(sums[key]/(n*d*slots)) if d else None
    def peak(key):
        series = sums[key]
        return float(series.max()/series.mean()) if series.mean() else None
    return dict(mean_private_kwh_per_dwelling=float(sums["meter"]/n),
                mean_combined_kwh_per_dwelling=float((sums["meter"]+sums["wet"][3:].sum())/n),
                occupancy_share=share("occupied", days), sleeping_share=share("asleep", days),
                awake_at_home_share=share("occupied", days)-share("asleep", days),
                weekday_presence=share("weekday", work), weekend_presence=share("weekend", days-work),
                weekday_09_17=share("weekday_daytime", work, 32), weekend_09_17=share("weekend_daytime", days-work, 32),
                wet_kwh_per_dwelling=dict(zip(WET, (sums["wet"]/n).tolist())),
                cycles=dict(zip(WET, sums["counts"].tolist())), unstarted=int(sums["pending"]),
                unstarted_kwh=float(sums["pending_kwh"]), clipped_kwh=float(sums["clipped_kwh"]),
                weighted_winter_week_peak_to_average=peak("winter"),
                weighted_apartment_winter_week_peak_to_average=peak("apartment"),
                weighted_mfh_winter_week_peak_to_average=peak("mfh"))


def _init(*args):
    global _worker_args
    os.environ.update(THREADS)
    _worker_args = args


def _work(task, args=None):
    b, p, options, mode, output = args or _worker_args
    k, indices = task
    t = _chunk(b, p, options, indices)
    if mode == "full":
        return t
    if mode == "shards":
        t.write(output / f"shard-{k:06d}")
    if mode == "buildings":
        names, first = np.unique(b["building"][indices], return_index=True)
        arrays = {name: np.add.reduceat(getattr(t, name), first, axis=0, dtype=float)
                  for name in ("private_meter_w", "private_gain_w", "wet_w", "occupancy", "sleeping")}
        np.savez(output / f"buildings-{k:06d}.npz", building=names, **arrays)
    return _summary(t, b, indices)


def _batches(b, size, buildings):
    order = np.arange(len(b["ids"]))
    if buildings:
        if (b["building"] == "").any():
            raise ValueError("BuildingEGID required for building aggregation")
        order = np.argsort(b["building"], kind="stable")
    first = 0
    while first < len(order):
        stop = min(first+size, len(order))
        if buildings:
            while stop < len(order) and b["building"][order[stop-1]] == b["building"][order[stop]]:
                stop += 1
        yield order[first:stop]
        first = stop


def _parallel(args, tasks, workers):
    if workers == 1:
        for task in tasks:
            yield _work(task, args)
        return
    # Keep the submission queue bounded even on Python 3.11/3.12.
    from collections import deque
    from itertools import islice
    with ProcessPoolExecutor(workers, initializer=_init, initargs=args) as pool:
        queue = deque(pool.submit(_work, job) for job in islice(tasks, 2*workers))
        while queue:
            yield queue.popleft().result()
            task = next(tasks, None)
            if task is not None:
                queue.append(pool.submit(_work, task))


def simulate(bundle, params=None, *, start_date="2050-01-01", n_days=365, seed=42, workers=1,
             chunk_size=8, mode="full", output=None, weekday_cluster_override=None,
             weekend_daytime_correction=False):
    """Full returns Traces. Summary, shards and buildings return reduced statistics."""
    if mode not in ("full", "summary", "shards", "buildings") or min(n_days, workers, chunk_size) < 1:
        raise ValueError("Invalid mode, duration, workers or chunk size")
    if mode in ("shards", "buildings") and not output:
        raise ValueError("Output directory required")
    if output:
        output = Path(output)
        output.mkdir(parents=True, exist_ok=True)
    b = bundle if isinstance(bundle, dict) else load_bundle(bundle)
    options = (str(start_date), n_days, seed, weekday_cluster_override, weekend_daytime_correction)
    args = (b, params or ApplianceParameters.default(), options, mode, output)
    tasks = enumerate(_batches(b, chunk_size, mode == "buildings"))
    results = _parallel(args, tasks, workers)
    if mode != "full":
        sums = next(results)
        for part in results:
            for k, value in part.items():
                sums[k] += value
        metrics = _metrics(sums, options, len(b["ids"]))
        if output:
            (output / "summary.json").write_text(json.dumps(metrics, indent=2)+"\n")
        return metrics
    shape = (len(b["ids"]), n_days*96)
    arrays = [np.empty(shape, dtype) for dtype in ("f4", "f4", bool, bool)]
    arrays.append(np.empty((*shape, 5), "f4"))
    ledger, metadata = [], {}
    offset = 0
    for part in results:
        for dest, name in zip(arrays, ("private_meter_w", "private_gain_w", "occupancy", "sleeping", "wet_w")):
            dest[offset:offset+len(part.ids)] = getattr(part, name)
        part.cycles["household"] += offset
        ledger.append(part.cycles)
        metadata.update(part.metadata)
        offset += len(part.ids)
    result = Traces(tuple(metadata), str(start_date), *arrays, np.concatenate(ledger), metadata)
    if output:
        result.write(output)
    return result
