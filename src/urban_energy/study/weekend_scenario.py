"""Deterministic weekend presence scenarios for independent weekday replays."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import NamedTuple, Sequence

import numpy as np
from numpy.typing import ArrayLike

from .thermal_recipes import draw_u64


class WeekendPresence(NamedTuple):
    occupancy_bool: np.ndarray
    sleeping_bool: np.ndarray
    provenance: str


def apply_weekend_daytime_presence(
    timestamps: Sequence[datetime],
    occupancy_bool: ArrayLike,
    sleeping_bool: ArrayLike,
    household_id: str,
    seed: int,
    daytime_stay_prob: float = 0.75,
    start_hour: int = 9,
    end_hour: int = 17,
) -> WeekendPresence:
    """Draw one stay per contiguous awake-away block in local weekend hours.

    A block ends at a sleeping/home slot, the daily window boundary, or a
    change of local date. Slot timestamps are interval starts. The household,
    seed, and block start determine the draw independently of other households.
    """
    if not 0.0 <= daytime_stay_prob <= 1.0:
        raise ValueError("daytime_stay_prob must be in [0, 1]")
    if not 0 <= start_hour < end_hour <= 24:
        raise ValueError("daytime hours must satisfy 0 <= start_hour < end_hour <= 24")
    occupied = np.array(occupancy_bool, dtype=bool, copy=True)
    sleeping = np.array(sleeping_bool, dtype=bool, copy=True)
    if occupied.shape != (len(timestamps),) or sleeping.shape != occupied.shape:
        raise ValueError("timestamps, occupancy and sleeping must have one entry per slot")

    previous_utc = None
    block_date = None
    stay = False
    for i, stamp in enumerate(timestamps):
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        utc = stamp.astimezone(timezone.utc)
        if previous_utc is not None and utc <= previous_utc:
            raise ValueError("timestamps must be strictly increasing in time")
        previous_utc = utc
        eligible = (
            stamp.weekday() >= 5 and start_hour <= stamp.hour < end_hour
            and not occupied[i] and not sleeping[i]
        )
        if not eligible:
            block_date = None
            continue
        if block_date != stamp.date():
            block_date = stamp.date()
            key = json.dumps(["weekend_daytime_presence_v1", int(seed), str(household_id),
                              utc.isoformat()])
            stay = daytime_stay_prob == 1.0 or draw_u64(key) < daytime_stay_prob
        occupied[i] = stay

    provenance = (
        f"weekend_daytime_presence_v1|seed={seed}|probability={daytime_stay_prob}"
        f"|local_hours={start_hour:02d}-{end_hour:02d}"
    )
    return WeekendPresence(occupied, sleeping, provenance)
