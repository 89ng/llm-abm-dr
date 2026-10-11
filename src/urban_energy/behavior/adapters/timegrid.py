"""Interval-overlap resampling onto a common simulation grid.

Source semantics: every input record is a piecewise-constant value that holds
over ``[start_s, end_s)`` (the archived traces use "snapshot controls the
following interval", see docs/handoff/05_REPLAY_TESTING.md).

Resampling rules (declared, deterministic):

- ``numeric``   : the target-bin value is the energy-conserving weighted mean
                  ``sum(value * overlap_s) / covered_s`` -- i.e. power = energy
                  / interval length.  A bin whose source coverage is partial
                  yields ``value=None`` plus its coverage fraction so callers
                  can flag instead of silently treating unknown as 0.
- ``categorical`` / ``boolean`` : the value of the source interval with the
                  largest overlap share wins; ties break to the earlier source
                  interval.  Activity names and booleans are never
                  interpolated.  On a divided grid (e.g. 900 s -> 300 s) this
                  exactly conserves occupancy duration.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal

ResampleKind = Literal["numeric", "categorical", "boolean"]


@dataclass(frozen=True)
class IntervalValue:
    """Piecewise-constant ``value`` over ``[start_s, end_s)``."""

    start_s: int
    end_s: int
    value: object

    def __post_init__(self) -> None:
        if self.end_s <= self.start_s:
            raise ValueError(
                f"empty interval [{self.start_s}, {self.end_s})")


@dataclass(frozen=True)
class ResampleResult:
    """One target bin of :func:`resample_intervals`."""

    start_s: int
    end_s: int
    value: object          # None when the bin has no usable coverage
    coverage: float        # fraction of the bin covered by source data [0,1]


def _overlap(a0: int, a1: int, b0: int, b1: int) -> int:
    return max(0, min(a1, b1) - max(a0, b0))


def resample_bin(
    intervals: Iterable[IntervalValue],
    start_s: int,
    end_s: int,
    kind: ResampleKind,
) -> ResampleResult:
    """Resample a single target bin ``[start_s, end_s)``."""
    parts: list[tuple[int, object]] = []  # (overlap_s, value)
    covered = 0
    for iv in intervals:
        if iv.end_s <= start_s or iv.start_s >= end_s:
            continue
        ov = _overlap(iv.start_s, iv.end_s, start_s, end_s)
        if ov > 0:
            parts.append((ov, iv.value))
            covered += ov
    span = end_s - start_s
    coverage = covered / span if span else 0.0
    if not parts:
        return ResampleResult(start_s, end_s, None, 0.0)
    if kind == "numeric":
        if covered < span:
            # partial coverage: honest unknown, not zero-padded energy
            return ResampleResult(start_s, end_s, None, coverage)
        num = sum(ov * float(v) for ov, v in parts)
        return ResampleResult(start_s, end_s, num / covered, coverage)
    # categorical / boolean: largest share wins; earliest source interval
    # wins ties (parts is in source order).
    best = parts[0]
    for p in parts[1:]:
        if p[0] > best[0]:
            best = p
    return ResampleResult(start_s, end_s, best[1], coverage)


def resample_intervals(
    intervals: list[IntervalValue],
    grid_dt_s: int,
    start_s: int,
    n_steps: int,
    kind: ResampleKind,
) -> list[ResampleResult]:
    """Resample ``intervals`` onto ``n_steps`` bins of ``grid_dt_s``.

    ``intervals`` must be sorted by ``start_s`` and non-overlapping.
    """
    if grid_dt_s <= 0 or n_steps < 0:
        raise ValueError("grid_dt_s must be > 0 and n_steps >= 0")
    out: list[ResampleResult] = []
    idx = 0
    n = len(intervals)
    for k in range(n_steps):
        b0 = start_s + k * grid_dt_s
        b1 = b0 + grid_dt_s
        while idx < n and intervals[idx].end_s <= b0:
            idx += 1
        # collect the (few) overlapping source intervals
        win: list[IntervalValue] = []
        j = idx
        while j < n and intervals[j].start_s < b1:
            win.append(intervals[j])
            j += 1
        out.append(resample_bin(win, b0, b1, kind))
    return out


def coverage_seconds(intervals: Iterable[IntervalValue], lo_s: int, hi_s: int) -> int:
    """Total seconds of [lo_s, hi_s) covered by ``intervals``."""
    return sum(_overlap(iv.start_s, iv.end_s, lo_s, hi_s) for iv in intervals)
