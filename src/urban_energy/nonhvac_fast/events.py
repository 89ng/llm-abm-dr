"""Sparse event kernels. All powers are kW until the wet ledger boundary."""
from dataclasses import dataclass
from math import ceil

import numpy as np

from .behavior import WET, starts


@dataclass
class WetJob:
    """One sampled request. A missing placement leaves its program intact."""

    channel: int
    requested_slot: int
    minutes: float
    power_kw: float
    slot: int | None = None
    watts: np.ndarray | None = None


class _EventDraws:
    """Batch-generate variates while keeping sparse event logic shared with replay.

    Each cooking block needs at most ten uniforms (durations, mode, gap,
    placement attempts and energies). Each wet event needs at most five.
    Days are independent even when a neighboring day has no events.
    """
    def __init__(self, rng, n, max_blocks):
        self.uniforms = rng.random((n, 10*max_blocks+5*len(WET)))
        self.normals = rng.standard_normal((n, len(WET)))

    def day(self, d):
        self.u = iter(self.uniforms[d].tolist())
        self.z = iter(self.normals[d].tolist())
        return self

    def random(self):
        return next(self.u)

    def uniform(self, lo, hi):
        return lo + next(self.u)*(hi-lo)

    def integers(self, high):
        return int(next(self.u)*high)

    def normal(self, mean, std):
        return mean+std*next(self.z)


def cycle_profiles(name, durations, power, p):
    """Interpolate every program on its actual (possibly fractional) midpoint grid."""
    elapsed = np.arange(0., max(durations), 15.)
    minutes = np.asarray(durations)[:, None]
    span = np.clip(minutes-elapsed, 0, 15)
    phase = p.CYCLE_PHASE_PROFILES[name]
    factor = np.interp((elapsed+span/2)/minutes, np.linspace(0, 1, len(phase)), phase)
    if len(phase) > 1:
        factor /= sum(phase)/len(phase)
    return np.asarray(power)[:, None] * factor * span / 15 * 1000


def sample_program(name, rng, p):
    programs = p.WET_APPLIANCE_PROGRAM_MIX.get(name)
    if programs:
        threshold = rng.random()*sum(x["probability"] for x in programs)
        for program in programs:
            threshold -= program["probability"]
            if threshold < 0:
                break
        duration = rng.uniform(*program["duration"])
        energy = program["energy"]
    else:
        mix = p.DISHWASHER_PROGRAM_MIX
        if name == "dishwasher":
            spec = mix["express" if rng.random() < mix["express_probability"] else "normal"]
        else:
            spec = p.CYCLE_APPLIANCES[name]
        mean, std, low, high = spec
        duration = min(high, max(low, rng.normal(mean, std)))
        if name == "dishwasher":
            energy = p.DISHWASHER_EVENT_ENERGY_RANGE_KWH["express" if duration <= mix["express"][3] else "normal"]
        else:
            energy = p.CYCLE_EVENT_ENERGY_RANGE_KWH[name]
    return duration, rng.uniform(*energy)/max(duration/60, .25)


def start_slot(first, last, minutes, rng, home, p, earliest=0):
    steps = ceil(minutes/15)
    jitter = round(p.ACTIVITY_EVENT_START_JITTER_MINUTES/15) if p.ENABLE_ACTIVITY_EVENT_START_JITTER else 0
    low = max(earliest, first*4-jitter)
    high = min(max(0, 96-steps), max(first*4, last*4-steps)+jitter)
    if low > high:
        return None
    if home is None:
        return int(rng.integers(low, high+1))
    slots = np.flatnonzero(home[low:high+1])
    return low + int(slots[rng.integers(len(slots))]) if len(slots) else None


def distribute(row, slot, duration, power):
    for j in range(slot, min(96, slot+ceil(duration/15))):
        row[j] += min(15., duration)*power/15
        duration -= 15


def cook_event(first, last, stove, oven, row, rng, home, members, p):
    durations = p.EVENT_DURATION_APPLIANCES
    sd = max(5, rng.uniform(*durations["electric_stove"])) if stove else 0
    od = 0
    if oven:
        if rng.random() < p.OVEN_LONG_EVENT_PROBABILITY:
            od = rng.uniform(*p.OVEN_LONG_EVENT_DURATION_RANGE_MINUTES)
        else:
            od = max(5, rng.uniform(*durations["oven"]))
    mode = "simultaneous"
    if stove and oven:
        modes = p.COOKING_STOVE_OVEN_TIMING_MODES
        mode = modes[rng.integers(len(modes))]
        gap = rng.uniform(*p.COOKING_STOVE_OVEN_GAP_MINUTES)
    duration = max(sd, od) if mode == "simultaneous" else sd+gap+od
    s = o = start_slot(first, last, duration, rng, home, p)
    if stove and oven:
        if s is None:
            s = start_slot(first, last, sd, rng, home, p)
            o = start_slot(first, last, od, rng, home, p)
        elif mode == "stove_after_oven":
            s += ceil((od+gap)/15)
        elif mode == "oven_after_stove":
            o += ceil((sd+gap)/15)
    finish = 0
    if stove and s is not None:
        kw = rng.uniform(*p.ELECTRIC_STOVE_EVENT_ENERGY_BY_MEMBERS_KWH[members])/max(.25, sd/60)
        distribute(row, s, sd, kw)
        finish = s+ceil(sd/15)
    if oven and o is not None:
        hours = max(.25, od/60)
        energy = hours*rng.uniform(*p.OVEN_EFFECTIVE_POWER_RANGE_KW)
        low, high = p.OVEN_EVENT_ENERGY_BOUNDS_KWH["long" if od > durations["oven"][1] else "normal"]
        distribute(row, o, od, min(high, max(low, energy))/hours)
        finish = max(finish, o+ceil(od/15))
    return finish


def events(app, home, members, rng, p, exact):
    """Process fitted events in dependency order. A day has at most one job per wet channel."""
    n = len(home)
    cooking = np.zeros((n, 96))
    jobs = [[] for _ in range(n)]
    wet = {name: np.where(seq.any(axis=1), seq.argmax(axis=1), -1)
           for name, seq in app.items() if name in WET and name not in p.EXCLUDED_LOAD_APPLIANCES}
    stove, oven = app["electric_stove"], app["oven"]
    blocks = [[] for _ in range(n)]
    mask = stove | oven
    days, first = np.nonzero(starts(mask))
    _, last = np.nonzero(starts(mask[:, ::-1])[:, ::-1])
    for d, a, b in zip(days, first, last):
        blocks[d].append((int(a), int(b)+1))
    transfer = ceil(p.DRYER_TRANSFER_DELAY_MINUTES/15)
    draws = None if exact else _EventDraws(rng, n, 12)
    pending = [[] for _ in WET]
    for d in range(n):
        if not blocks[d] and all(hours[d] < 0 for hours in wet.values()):
            continue
        day_rng = rng if exact else draws.day(d)
        washer_end = last_finish = 0
        for channel in (1, 2, 3, 4, 0):
            if channel == 0:
                for a, b in blocks[d]:
                    end = cook_event(a, b, stove[d, a:b].any(), oven[d, a:b].any(),
                                     cooking[d], day_rng, home[d], members, p)
                    last_finish = max(last_finish, end)
            name = WET[channel]
            if name not in wet or wet[name][d] < 0:
                continue
            hour = int(wet[name][d])
            minutes, power = sample_program(name, day_rng, p)
            job = WetJob(channel, hour * 4, minutes, power)
            pending[channel].append((d, job))
            slot = None
            if channel == 0 and last_finish:
                delay = day_rng.uniform(*p.DISHWASHER_AFTER_COOKING_DELAY_RANGE_MINUTES)
                slot = start_slot(hour, hour+1, minutes, day_rng, home[d], p, last_finish+ceil(delay/15))
            if slot is None:
                slot = start_slot(hour, hour+1, minutes, day_rng, home[d], p)
            if slot is None:
                continue
            if channel in (2, 4) and washer_end:
                slot = max(slot, washer_end+transfer)
            if channel in (1, 3):
                washer_end = slot+ceil(minutes/15)
            job.slot = slot
    for channel, entries in enumerate(pending):
        if not entries:
            continue
        values = cycle_profiles(WET[channel], [j.minutes for _, j in entries],
                                [j.power_kw for _, j in entries], p)
        for (d, job), profile in zip(entries, values):
            job.watts = profile[:ceil(job.minutes/15)]
            jobs[d].append(job)
    return cooking*home, jobs
