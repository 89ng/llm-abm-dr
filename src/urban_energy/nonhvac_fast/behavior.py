"""Vectorized hourly chains and appliance occurrence. Rows are household-days."""
import hashlib

import numpy as np

H = np.arange(24)
Q = np.arange(96)
WET = ("dishwasher", "washer", "dryer", "shared_washer", "shared_dryer")


def stream(seed, hid, start, name):
    key = hashlib.sha256(f"{seed}|{hid}|{name}|{start}".encode()).digest()
    return np.random.default_rng(int.from_bytes(key[:8], "big"))


def hourly(bundle, indices, weekdays, seed, start, override=None, draws=None):
    """Run all seven chains across the batch. Optional draws use pipeline order."""
    if override not in (None, 0):
        raise ValueError("Only native and cluster 0 are compiled")
    n, days = len(indices), len(weekdays)
    if draws is None:
        draws = np.stack([stream(seed, bundle["ids"][i], start, "chains").random((days, 7, 24))
                          for i in indices])
    use_zero = (override == 0) & np.asarray(weekdays)
    cluster = np.where(use_zero, 0, bundle["native_cluster"][indices, None])
    keys = bundle["tuple_index"][indices[:, None], use_zero.astype(int)]
    occ = np.empty((n, days, 24), np.int8)
    raw = np.empty((n, days, 6, 24), np.int8)
    occ[..., 0] = draws[:, :, 0, 0] >= 1 - bundle["p0"][cluster]
    states = np.zeros((n, days, 6), np.int8)
    for h in range(24):
        if h:
            p = bundle["P_hourly"][cluster, h-1, occ[..., h-1], 0]
            occ[..., h] = draws[:, :, 0, h] >= p
        prob = bundle["transition"][keys[..., None], np.arange(6), h, states]
        states = (draws[:, :, 1:, h] >= 1-prob).astype(np.int8)
        raw[..., h] = states
    return occ.astype(bool), (raw & occ[:, :, None, :]).astype(bool), cluster


def jitter(occ, rng, p, exact=False):
    if not p.ENABLE_OCCUPANCY_TRANSITION_JITTER:
        return occ.repeat(4, axis=1)
    radius = round(p.OCCUPANCY_TRANSITION_JITTER_MINUTES/15)
    i, h = np.nonzero(occ[:, 1:] != occ[:, :-1])
    raw = (h+1)*4
    upper = np.where(i == np.roll(i, -1), np.roll(raw, -1)-1, 95)
    if len(i):
        upper[-1] = 95
    # Reserve a draw per potential boundary. Weekday changes must not advance
    # the weekend stream. Single-day replay consumes only actual transitions.
    shifts = (rng.integers(-radius, radius+1, len(i)) if exact else
              rng.integers(-radius, radius+1, (len(occ), 23))[i, h])
    shifted = np.minimum(raw + shifts, upper)
    # Enforce a one-slot gap even for successive extreme shifts.
    rank = np.arange(len(i))
    shifted = np.maximum.accumulate(np.maximum(shifted, 1) + i*96 - rank) + rank - i*96
    profile = np.zeros((len(occ), 96), np.int8)
    profile[:, 0] = occ[:, 0]
    profile[i, shifted] = 1
    return (profile.cumsum(axis=1, dtype=np.int8) & 1).astype(bool)


def choose(weights, u):
    """Inverse CDF on the final axis, with -1 for empty support."""
    cdf = weights.cumsum(axis=1)
    return np.where(cdf[:, -1] > 0, (cdf > (u*cdf[:, -1])[:, None]).argmax(axis=1), -1)


def starts(mask):
    return mask & ~np.pad(mask[:, :-1], ((0, 0), (1, 0)))


def pick_blocks(mask, weights, count, rng, whole):
    # Sampling one active hour gives each block mass equal to the sum of
    # its hourly weights. Remove the entire selected block before the next draw.
    blocks = starts(mask).cumsum(axis=1)
    out = np.zeros_like(mask)
    remaining = mask.copy()
    rows = np.arange(len(mask))
    for rank in range(int(count.max(initial=0))):
        selected = choose(weights*remaining, rng.random(len(mask)))
        chosen = remaining & (blocks == blocks[rows, selected, None])
        chosen &= ((selected >= 0) & (count > rank))[:, None]
        out |= chosen if whole else starts(chosen)
        remaining &= ~chosen
    return out


def sessions(mask, weights, rate, nonworking, rng, p, tv):
    n = len(mask)
    lo, hi = p.TV_DAILY_SESSION_RANGE if tv else p.PC_DAILY_SESSION_RANGE
    count = np.where(rate >= 1, rng.integers(lo, hi+1, n), (rng.random(n) < rate).astype(int))
    day = np.isin(H, list(p.TV_DAYTIME_HOURS))
    multiplier = p.TV_NONWORKING_DAYTIME_WEIGHT_MULTIPLIER if tv else p.PC_NONWORKING_DAYTIME_WEIGHT_MULTIPLIER
    weights = weights * mask * np.where(nonworking[:, None] & day, multiplier, 1.)
    if tv:
        count += ((rate < 1) & (rate >= p.TV_EXTRA_SESSION_THRESHOLD) & (count > 0)
                  & (rng.random(n) < p.TV_EXTRA_SESSION_PROBABILITY))
        weights *= np.where(np.isin(H, list(p.TV_EVENING_HOURS)), p.TV_EVENING_WEIGHT, 1.)
        prefer = nonworking & (rate >= 1) & (mask & day).any(axis=1) & (
            rng.random(n) < p.TV_NONWORKING_DAYTIME_SESSION_PROBABILITY)
    result = np.zeros_like(mask)
    for rank in range(max(hi, 2 if tv else 1)):
        w = np.where(prefer[:, None] & ~day, 0., weights) if tv and rank == 0 else weights
        idx = choose(w, rng.random(n))
        weights[np.arange(n), idx] = 0
        active = (idx >= 0) & (count > rank)
        if tv:
            duration = 1 + (rng.random(n) < p.TV_SESSION_CONTINUE_PROBABILITY)
            maximum = 2
        else:
            lo_d, maximum = p.PC_SESSION_DURATION_HOURS
            duration = rng.integers(lo_d, maximum+1, n)
        for offset in range(maximum):
            t = np.minimum(idx+offset, 23)
            active &= (duration > offset) & (idx+offset < 24) & mask[np.arange(n), t]
            result[np.arange(n), t] |= active
    return result


def occurrences(b, i, acts, cluster, rng, p):
    cook, laundry, dish, fun, work, sleep = acts
    days = len(cook)
    base = b["hour_weights"][cluster]
    def owns(name):
        return b[p.APPLIANCE_SHORT_TO_COUNT[name]][i] > 0

    def rate(name, table=None):
        return (table or p.USAGE_LEVEL_TO_DAILY_MEAN)[b[p.APPLIANCE_SHORT_TO_USAGE[name]][i]]

    app = {"refrigerator": np.full_like(cook, owns("refrigerator"))}
    allowed = p.DEFAULT_ACTIVITY_ALLOWED_HOURS.get("cooking", range(24))
    cook = cook & np.isin(H, list(allowed))
    primary = True
    for name in ("electric_stove", "microwave", "oven", "kettle"):
        app[name] = np.zeros_like(cook)
        if owns(name):
            mean = rate(name, p.OVEN_USAGE_LEVEL_TO_DAILY_MEAN if name == "oven"
                        else p.COOKING_USAGE_LEVEL_TO_DAILY_MEAN)
            if primary:
                count = int(mean) + (rng.random(days) < mean % 1)
                app[name] = pick_blocks(cook, base[:, 0], count, rng, True)
                primary = False
            else:
                hours = p.EXPECTED_HOURS["cooking"]
                prob = min(mean/hours, 1) if hours > 0 else 0
                app[name] = cook & (rng.random(cook.shape) < prob*base[:, 0]*24)
    wash = pick_blocks(laundry, 1., owns("washer") & (rng.random(days) < rate("washer")), rng, False)
    dry = wash & (owns("dryer") & (rng.random(days) < rate("dryer")))[:, None]
    shared = b["washer_dryer_shared"][i]
    for name, seq in zip(WET[1:], (wash, dry, wash, dry)):
        app[name] = seq & (shared == name.startswith("shared_"))
    chosen = choose(dish * base[:, 2], rng.random(days))
    app["dishwasher"] = (H == chosen[:, None]) & (
        owns("dishwasher") & (rng.random(days) < rate("dishwasher", p.DISHWASHER_USAGE_LEVEL_TO_DAILY_MEAN)))[:, None]
    nonworking = np.full(days, b["nonworking"][i])
    tv = sessions(fun, base[:, 3], owns("television")*rate("television"), nonworking, rng, p, True)
    pc = owns("desktop_and_laptop")*rate("desktop_and_laptop")
    app["television"] = tv
    app["desktop_and_laptop"] = (sessions(fun & ~tv, base[:, 3], pc, nonworking, rng, p, False)
                                 | sessions(work, base[:, 4], pc, nonworking, rng, p, False))
    return app
