"""Matched evening metrics on piecewise-linear, local-time temperature paths."""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite

from ..comfort.evaluator import positive_degree_hours

HOUR = 3600


@dataclass(frozen=True)
class TemperatureSegment:
    """Seconds on one common axis. Occupancy and applied setpoint are step functions."""

    start_s: float
    end_s: float
    t_start_C: float
    t_end_C: float
    occupied: bool
    setpoint_C: float | None = None
    t_mass_start_C: float | None = None
    t_mass_end_C: float | None = None

    def __post_init__(self):
        if self.end_s <= self.start_s or not all(
            isfinite(v)
            for v in (
                self.start_s,
                self.end_s,
                self.t_start_C,
                self.t_end_C,
                self.setpoint_C,
                self.t_mass_start_C,
                self.t_mass_end_C,
            )
            if v is not None
        ):
            raise ValueError("invalid temperature segment")

    @classmethod
    def from_trace(cls, row: dict, person_id: str) -> TemperatureSegment:
        occupied = row["persons_present"].get(person_id, row["household_occupied"])
        if occupied is None:
            raise ValueError("reference occupancy unavailable")
        return cls(
            row["start_s"],
            row["end_s"],
            row["t_start_C"],
            row["t_end_C"],
            occupied,
            row["setpoint_C"],
            row["t_mass_start_C"],
            row["t_mass_end_C"],
        )

    def at(self, t: float, operative: bool = False) -> float:
        f = (t - self.start_s) / (self.end_s - self.start_s)
        air = self.t_start_C + f * (self.t_end_C - self.t_start_C)
        if not operative:
            return air
        if self.t_mass_start_C is None or self.t_mass_end_C is None:
            raise ValueError("operative temperature requires both mass endpoints")
        mass = self.t_mass_start_C + f * (self.t_mass_end_C - self.t_mass_start_C)
        return (air + mass) / 2


@dataclass(frozen=True)
class StatedTolerance:
    minimum_K: float
    maximum_K: float | None  # open >4 K category, only the upper excess bound is known


def stated_tolerance(response: str | None, evening: str | None = None) -> StatedTolerance | None:
    """Use only stated survey evidence. Missing answers never provide implicit consent."""
    if (evening or "").strip().casefold() == "never":
        return StatedTolerance(0, 0)
    token = (response or "").split("/")[0].strip().casefold().replace(" ", "").replace("–", "-")
    return {
        "0°c": StatedTolerance(0, 0),
        "1-2°c": StatedTolerance(1, 2),
        "3-4°c": StatedTolerance(3, 4),
        ">4°c": StatedTolerance(4, None),
        "morethan4°c": StatedTolerance(4, None),
    }.get(token)


@dataclass(frozen=True)
class EveningMetrics:
    baseline_cold_Kh: float
    arm_cold_Kh: float
    delta_cold_Kh: float
    service_Kh: float
    tail_service_Kh: float
    f_tail: float | None
    stated_excess_lower_Kh: float | None
    stated_excess_upper_Kh: float | None
    setpoint_violation_certain: bool | None
    setpoint_violation_possible: bool | None


def _window(path: Iterable[TemperatureSegment], start: float, end: float) -> list[TemperatureSegment]:
    segments = sorted((s for s in path if s.start_s < end and s.end_s > start), key=lambda s: s.start_s)
    if (
        not segments
        or segments[0].start_s > start
        or segments[-1].end_s < end
        or any(a.end_s != b.start_s for a, b in itertools.pairwise(segments))
    ):
        raise ValueError("evening path has gaps or overlaps")
    return segments


def paired_evening_metrics(
    baseline: Iterable[TemperatureSegment],
    arm: Iterable[TemperatureSegment],
    *,
    reference: Iterable[TemperatureSegment] | None = None,
    day_start_s: float = 0,
    tolerance: StatedTolerance | None = None,
    threshold_C: float = 19,
    event_end_hour: float = 19.0,
    operative: bool = False,
) -> EveningMetrics:
    """Standardize both arms to reference occupancy (baseline by default).

    Use the elapsed time of local midnight for day_start_s on a fixed civil day.
    For a DST change day supply the elapsed time of local 17:00 minus 17 hours.
    Setpoint incidence compares applied, piecewise-constant targets over the
    event itself, independently of room cooling or presence.
    """
    if not 17 < event_end_hour < 23:
        raise ValueError("Event must end strictly inside the evening window")
    start, split, end = (day_start_s + hour * HOUR for hour in (17, event_end_hour, 23))
    b = _window(baseline, start, end)
    a = _window(arm, start, end)
    ref = b if reference is None else _window(reference, start, end)
    paths = [b, a, ref]
    breaks = sorted(
        {start, split, end}
        | {seg.start_s for path in paths for seg in path if start < seg.start_s < end}
    )
    indices = [0, 0, 0]
    cold_b = cold_a = service = tail = lower = upper = 0.0
    max_setback = 0.0
    complete_targets = True
    for left, right in itertools.pairwise(breaks):
        for i, path in enumerate(paths):
            if path[indices[i]].end_s <= left:
                indices[i] += 1
        base, treatment, mask = (p[i] for p, i in zip(paths, indices))
        if left < split:
            if base.setpoint_C is None or treatment.setpoint_C is None:
                complete_targets = False
            else:
                max_setback = max(max_setback, base.setpoint_C - treatment.setpoint_C)
        if not mask.occupied:
            continue
        dt = right - left
        b0, b1 = base.at(left, operative), base.at(right, operative)
        a0, a1 = treatment.at(left, operative), treatment.at(right, operative)
        cold_b += positive_degree_hours(threshold_C - b0, threshold_C - b1, dt)
        cold_a += positive_degree_hours(threshold_C - a0, threshold_C - a1, dt)
        d0, d1 = b0 - a0, b1 - a1
        loss = positive_degree_hours(d0, d1, dt)
        service += loss
        if left >= split:
            tail += loss
        if tolerance is not None:
            upper += positive_degree_hours(d0 - tolerance.minimum_K, d1 - tolerance.minimum_K, dt)
            if tolerance.maximum_K is not None:
                lower += positive_degree_hours(d0 - tolerance.maximum_K, d1 - tolerance.maximum_K, dt)

    def incidence(bound: float | None) -> bool | None:
        if bound is None:
            return None
        if max_setback > bound:
            return True
        return False if complete_targets else None

    return EveningMetrics(
        cold_b,
        cold_a,
        cold_a - cold_b,
        service,
        tail,
        tail / service if service else None,
        lower if tolerance and tolerance.maximum_K is not None else None,
        upper if tolerance else None,
        incidence(tolerance.maximum_K) if tolerance else None,
        incidence(tolerance.minimum_K) if tolerance else None,
    )


def habitual_evening_temperatures(
    history: Iterable[TemperatureSegment],
    *,
    before_s: float,
    local_midnight_s: float = 0,
    operative: bool = False,
) -> dict[int, float | None]:
    """Duration-weighted occupied means for comparable pre-treatment days on a local axis."""
    sums = {hour: 0.0 for hour in range(17, 23)}
    counts = sums.copy()
    for seg in history:
        if not seg.occupied:
            continue
        left = seg.start_s
        until = min(before_s, seg.end_s)
        while left < until:
            hour = (left - local_midnight_s) // HOUR
            right = min(until, local_midnight_s + (hour + 1) * HOUR)
            h = int(hour % 24)
            if h in sums:
                sums[h] += (seg.at(left, operative) + seg.at(right, operative)) * (right - left) / 2
                counts[h] += right - left
            left = right
    return {h: sums[h] / counts[h] if counts[h] else None for h in sums}
