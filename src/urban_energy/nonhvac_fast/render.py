"""Dense 15-minute kernels shared by annual runs and single-day oracle replay."""
from dataclasses import dataclass

import numpy as np

from .behavior import Q, WET, choose, jitter, starts
from .events import events, start_slot, distribute
from .params import ApplianceParameters


@dataclass(frozen=True)
class Home:
    members: int
    rooms: float
    house: bool
    televisions: int
    computers: int
    computer_usage: int
    refrigerators: int


def refrigerator(mean, rng, p):
    n = len(mean)
    duty = rng.uniform(*p.REFRIGERATOR_DUTY_RANGE, n)
    lo, hi = p.REFRIGERATOR_PERIOD_RANGE
    period = rng.integers(lo, hi+1, n)
    phase = rng.integers(0, period)
    on = np.maximum(1, np.rint(duty*period))
    cycling = (Q+phase[:, None]) % period[:, None] < on[:, None]
    sigma = p.REFRIGERATOR_HALF_HOUR_NOISE
    raw = rng.lognormal(-.5*sigma**2, sigma, (n, 96))
    raw *= cycling * (1+p.REFRIGERATOR_DIURNAL_AMPLITUDE*np.sin(2*np.pi*(Q/96-p.REFRIGERATOR_PHASE)))
    return mean[:, None]*raw/raw.mean(axis=1, keepdims=True)


def base(home, rng, p, n):
    table = p.HOUSE_BASE_LOAD_BY_MEMBERS_KW if home.house else p.APARTMENT_BASE_LOAD_BY_MEMBERS_KW
    stats = table[home.members]
    mean = rng.triangular(stats["q1"], stats["median"], stats["q3"], n)
    fridge = mean*rng.uniform(*p.CALIBRATED_BASE_REFRIGERATOR_SHARE_RANGE, n)
    raw = rng.normal(1., p.MISC_BASE_HALF_HOUR_NOISE, (n, 96))
    raw *= 1+p.MISC_BASE_DIURNAL_AMPLITUDE*np.sin(2*np.pi*(Q/96-p.MISC_BASE_PHASE))
    np.maximum(raw, p.MISC_BASE_MIN_MULTIPLIER, out=raw)
    load = (mean-fridge)[:, None]*raw/raw.mean(axis=1, keepdims=True) + refrigerator(fridge, rng, p)
    return load


def kitchen(load, awake, cooking, members, rng, p, exact):
    if not p.ENABLE_SMALL_KITCHEN_PLUG_EVENTS:
        return
    n = len(load)
    enabled = rng.random(n) < p.SMALL_KITCHEN_EVENT_PROBABILITY_BY_MEMBERS[members]
    if exact and not enabled[0]:
        return
    counts, weights = p.SMALL_KITCHEN_EVENT_COUNT_WEIGHTS_BY_MEMBERS[members]
    count = rng.choice(counts, n, p=np.array(weights)/sum(weights))*enabled
    window = np.zeros(96)
    for a, b, w in reversed(p.SMALL_KITCHEN_DAYTIME_WINDOWS):
        window[(Q >= a*4) & (Q < b*4)] = w
    prob = awake * window * np.where(cooking > 0, p.SMALL_KITCHEN_COOKING_OVERLAP_WEIGHT, 1.)
    duration = max(.25, p.SMALL_KITCHEN_EVENT_DURATION_MINUTES/60)
    if exact:
        slots = np.flatnonzero(prob[0])
        if len(slots):
            w = prob[0, slots]
            chosen = rng.choice(slots, min(len(slots), count[0]), replace=False, p=w/w.sum())
            load[0, chosen] += rng.uniform(*p.SMALL_KITCHEN_EVENT_ENERGY_RANGE_KWH, len(chosen))/duration
        return
    for rank in range(max(counts)):
        slot = choose(prob, rng.random(n))
        prob[np.arange(n), slot] = 0
        energy = rng.uniform(*p.SMALL_KITCHEN_EVENT_ENERGY_RANGE_KWH, n)
        load[np.arange(n), slot] += energy/duration*((slot >= 0) & (count > rank))


def screens(home, app, ratings, occupied, rng, p, exact):
    n = len(occupied)
    tv = app["television"].astype(float)
    if home.televisions >= 2:
        prob = p.TV_SECOND_DEVICE_PROBABILITY_BY_MEMBERS[min(home.members, 3)]
        tv *= 1+(rng.random(tv.shape) < prob)
    tv = tv.repeat(4, axis=1)*ratings.get("television", 0.)
    name = "desktop_and_laptop"
    pc = app[name].repeat(4, axis=1).astype(float)*ratings.get(name, 0.)
    multiple = np.isin(Q//4, list(p.DESKTOP_LAPTOP_DAYTIME_MULTI_DEVICE_HOURS)) & (
        home.computers >= 2 and home.members >= 2)
    if exact:
        for slot in np.flatnonzero(app[name][0].repeat(4)):
            if multiple[slot] and rng.random() < p.DESKTOP_LAPTOP_DAYTIME_TWO_DEVICE_PROBABILITY:
                pc[0, slot] *= 2
            pc[0, slot] *= rng.uniform(*p.DESKTOP_LAPTOP_WORKING_USE_MULTIPLIER_RANGE)
    else:
        pc *= 1+(multiple & (rng.random((n, 96)) < p.DESKTOP_LAPTOP_DAYTIME_TWO_DEVICE_PROBABILITY))
        pc *= rng.uniform(*p.DESKTOP_LAPTOP_WORKING_USE_MULTIPLIER_RANGE, (n, 96))
    if "television" in p.OCCUPANCY_GATED_LOAD_APPLIANCES:
        tv *= occupied
    if name in p.OCCUPANCY_GATED_LOAD_APPLIANCES:
        pc *= occupied
    return tv, pc


def optional_events(app, occupied, rng, ratings, p):
    out = np.zeros_like(occupied, dtype=float)
    for name in app:
        if name not in ratings:
            continue
        if name == "refrigerator" and not p.REFRIGERATOR_INCLUDED_IN_CALIBRATED_BASE:
            if app[name].any():
                out += refrigerator(ratings[name][:, 0], rng, p)
        elif name in p.SHORT_USE_APPLIANCES:
            _, lo, hi = p.SHORT_USE_APPLIANCES[name]
            for d, h in zip(*np.nonzero(app[name])):
                minutes = rng.uniform(lo, hi)
                out[d, h*4+rng.integers(4)] += ratings[name][d, 0]*minutes/15
        elif name in ("vacuum", "air_conditioner"):
            mask = app[name]
            gated = name in p.OCCUPANCY_GATED_LOAD_APPLIANCES
            for (d, first), last in zip(zip(*np.nonzero(starts(mask))),
                                        np.nonzero(starts(mask[:, ::-1])[:, ::-1])[1]):
                minutes = rng.uniform(*p.EVENT_DURATION_APPLIANCES[name])
                slot = start_slot(first, last+1, minutes, rng, occupied[d] if gated else None, p)
                if slot is not None:
                    row = np.zeros(96)
                    distribute(row, slot, minutes, ratings[name][d, 0])
                    out[d] += row*occupied[d] if gated else row
    return out


def render(home, app, occupied, sleep, rng, p, exact=False, optional_rng=None):
    """Return non-wet watts and full, unscheduled wet jobs for each day."""
    n = len(occupied)
    extra = optional_rng if optional_rng is not None else rng
    ratings = {}
    for name in app:
        if name in p.EXCLUDED_LOAD_APPLIANCES:
            continue
        key = p.APPLIANCE_POWER_ALIAS.get(name, name)
        limits = p.SHORT_USE_APPLIANCE_POWER_RANGE_W.get(key, p.APPLIANCE_EFFECTIVE_POWER_RANGE_W.get(key))
        source = extra if name in ("vacuum", "air_conditioner") else rng
        watts = source.uniform(*limits, (n, 1)) if limits else np.full((n, 1), p.APPLIANCE_EFFECTIVE_POWER_W[key])
        ratings[name] = watts/1000
    cooking, jobs = events(app, occupied, home.members, rng, p, exact)
    load = cooking + optional_events(app, occupied, extra, ratings, p)
    tv, pc = screens(home, app, ratings, occupied, rng, p, exact)
    load += tv + pc + base(home, rng, p, n)
    if p.ENABLE_EXTRA_REFRIGERATORS:
        for _ in range(home.refrigerators-1):
            load += refrigerator(extra.uniform(*p.EXTRA_REFRIGERATOR_MEAN_POWER_RANGE_KW, n), extra, p)
    lighting = home.rooms*rng.uniform(*p.LIGHTING_POWER_PER_ROOM_RANGE_W, (n, 1))/1000
    awake = occupied & ~sleep
    if p.ENABLE_DAYTIME_MISC_LOAD:
        mean = extra.uniform(*p.DAYTIME_MISC_LOAD_RANGE_KW, (n, 1))
        dist = np.minimum(Q/4-p.DAYTIME_MISC_START_HOUR, p.DAYTIME_MISC_END_HOUR-Q/4)
        shape = np.clip(dist/max(.25, p.DAYTIME_MISC_RAMP_HOURS), 0, 1)
        scale = np.where(sleep, p.DAYTIME_MISC_SLEEPING_MULTIPLIER, np.where(
            occupied, p.DAYTIME_MISC_OCCUPIED_MULTIPLIER, p.DAYTIME_MISC_UNOCCUPIED_MULTIPLIER))
        noise = extra.normal(1, p.DAYTIME_MISC_NOISE, (n, (shape > 0).sum()))
        load[:, shape > 0] += mean*(shape*scale)[:, shape > 0]*np.maximum(noise, 0)
    charger = rng.uniform(*p.DEVICE_CHARGER_LOAD_RANGE_KW, (n, 1))
    if exact:
        load[awake] += charger[0, 0]*np.maximum(0, rng.normal(1, p.DEVICE_CHARGER_NOISE, awake.sum()))
    else:
        load += charger*awake*np.maximum(0, rng.normal(1, p.DEVICE_CHARGER_NOISE, awake.shape))
    if home.computers and home.computer_usage:
        enabled = rng.random((n, 1)) < p.EXTERNAL_MONITOR_OWNERSHIP_PROBABILITY
        if not exact or enabled[0, 0]:
            load += enabled*(pc > 0)*rng.uniform(*p.EXTERNAL_MONITOR_POWER_RANGE_KW, (n, 1))
    if home.televisions:
        enabled = rng.random((n, 1)) < p.SET_TOP_BOX_OWNERSHIP_PROBABILITY
        if not exact or enabled[0, 0]:
            standby = rng.uniform(*p.SET_TOP_BOX_STANDBY_POWER_RANGE_KW, (n, 1))
            active = rng.uniform(*p.SET_TOP_BOX_ACTIVE_POWER_RANGE_KW, (n, 1))
            load += enabled*np.where(tv > 0, active, standby)
    kitchen(load, awake, cooking, home.members, rng, p, exact)
    if exact:
        load[awake] += lighting[0, 0]*(rng.random(awake.sum()) < p.lighting[awake[0]])
    else:
        load += lighting*awake*(rng.random(awake.shape) < p.lighting)
    return load*1000, jobs


class RenderedJobs(list):
    """The exact oracle iterates placements only. Keep every request alongside that view."""

    def __init__(self, obligations):
        self.obligations = tuple(obligations)
        super().__init__((j.channel, j.slot, j.watts) for j in obligations if j.slot is not None)


def render_day(sim, rng, params=None):
    """Replay a single fitted sim record with the wrapper's exact draw order."""
    p = params or ApplianceParameters.default()
    row = sim["sim_row"]
    home = Home(int(row["Total_number_members"]), float(row["rooms"]), row["housing_type"] == "House",
                int(row["television_count"]), int(row["desktop_and_laptop_count"]),
                int(row["desktop_and_laptop_usage"]), int(row["refrigerator_count"]))
    occupied = jitter(np.asarray(sim["occ_24"], bool)[None], rng, p, exact=True)
    sleep = np.asarray(sim["act_seqs"]["sleeping"], bool)[None].repeat(4, axis=1)
    app = {key: np.asarray(seq, bool)[None] for key, seq in sim["app_use"].items()}
    meter, jobs = render(home, app, occupied, sleep, rng, p, exact=True)
    wet = np.zeros((96, len(WET)))
    placements = RenderedJobs(jobs[0])
    for channel, slot, values in placements:
        if slot < 96:
            wet[slot:slot+len(values), channel] = values[:96-slot]
    history = np.column_stack((meter[0]+wet[:, :3].sum(axis=1), occupied[0], sleep[0] & occupied[0]))
    return history, wet, placements
