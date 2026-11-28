"""EPW / TMY weather adapter (docs/handoff/05_REPLAY_TESTING.md).

Semantics declared and tested (D07):

- EPW ``hour`` runs 1..24 and ``minute`` is 0 in the source files.  Row
  ``hour=H`` describes the *preceding* hour of local standard time
  ``[(H-1):00, H:00)`` (EnergyPlus convention); the adapter exposes
  ``hour_index = H-1`` of that date.  No daylight-saving shifting is applied.
- TMYx files stitch months from different source years (this file:
  Jan=1999 ... Nov=1997).  ``source_year`` is kept per row for provenance; the
  adapter never treats the file as one continuous calendar year.
- Radiation columns (GHI/DNI/DHI) are Wh/m2 integrated over the preceding
  hour; adapter outputs the interval-mean ``W/m2`` (same number, 1 h step).
- ``DATA PERIODS`` gives the TMY start weekday (Sunday here); the experiment
  weekday/weekend calendar is a separate configuration concern.
- Partial files (fixtures) are allowed: indexing is by (month, day,
  hour_index), lookups for absent cells raise ``KeyError`` -- unknown is not
  filled with 0.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# EPW field indices (0-based after CSV split)
COL_YEAR, COL_MONTH, COL_DAY, COL_HOUR, COL_MINUTE = 0, 1, 2, 3, 4
COL_DRY_BULB = 6
COL_DEW_POINT = 7
COL_RH = 8
COL_PRESSURE = 9
COL_GHI = 13
COL_DNI = 14
COL_DHI = 15
COL_WIND_DIR = 20
COL_WIND_SPEED = 21
EPW_MISSING_FLOAT = 99.9  # EPW uses 99/999/9999 sentinels per column
# per-column missing-data sentinels (EPW/IDD spec): a sentinel maps to None,
# never flows into physics as a normal value (round-2 review)
_COL_SENTINELS = {
    COL_DRY_BULB: 99.9, COL_DEW_POINT: 99.9, COL_RH: 999.0,
    COL_PRESSURE: 999999.0, COL_GHI: 9999.0, COL_DNI: 9999.0,
    COL_DHI: 9999.0, COL_WIND_DIR: 999.0, COL_WIND_SPEED: 999.0,
}


@dataclass(frozen=True)
class EpwWeatherPoint:
    """Interval-mean weather over one source hour (local standard time).

    Fields may be None when the source cell holds an EPW missing-data
    sentinel; consumers (``EpwWeatherProvider``) fail loudly on required
    fields rather than feeding sentinels into physics."""
    source_year: int
    month: int
    day: int
    hour: int             # raw EPW hour 1..24
    hour_index: int       # 0..23 = hour-1; interval [hour_index, hour_index+1)
    dry_bulb_C: float | None
    dew_point_C: float | None
    relative_humidity_pct: float | None
    pressure_Pa: float | None
    ghi_W_m2: float | None  # Wh/m2 over the hour == mean W/m2
    dni_W_m2: float | None
    dhi_W_m2: float | None
    wind_speed_m_s: float | None
    wind_direction_deg: float | None
    unit_note: str = "radiation=interval-mean W/m2;local standard time;no DST"


@dataclass
class EpwFile:
    path: str
    location: dict
    data_periods: dict
    # (month, day, hour_index) -> point
    cells: dict[tuple[int, int, int], EpwWeatherPoint] = field(default_factory=dict)
    n_rows: int = 0

    def at(self, month: int, day: int, hour_index: int) -> EpwWeatherPoint:
        """Look up the hour cell [hour_index, hour_index+1) of (month, day).

        ``hour_index`` 0..23.  KeyError for absent cells (e.g. partial
        fixtures) -- callers must not substitute zeros."""
        if not 0 <= hour_index <= 23:
            raise ValueError(f"hour_index {hour_index} outside 0..23")
        return self.cells[(month, day, hour_index)]


def _f(p: list[str], i: int) -> float | None:
    try:
        v = float(p[i])
    except (IndexError, ValueError):
        return None
    if _COL_SENTINELS.get(i) is not None and v >= _COL_SENTINELS[i]:
        return None  # EPW missing-data sentinel, not a physical value
    return v


def parse_epw(path: str | Path, *, allow_hour_end_minute: bool = False) -> EpwFile:
    """Parse EPW cells, optionally accepting minute 60 for hour-end labels."""
    path = Path(path)
    epw = EpwFile(path=str(path), location={}, data_periods={})
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            if ln.startswith("LOCATION,"):
                p = ln.split(",")
                epw.location = {
                    "city": p[1] if len(p) > 1 else "",
                    "latitude": _f(p, 6), "longitude": _f(p, 7),
                    "gmt_offset_h": _f(p, 8), "elevation_m": _f(p, 9)}
                continue
            if ln.startswith("DATA PERIODS,"):
                p = ln.split(",")
                epw.data_periods = {
                    "n_periods": p[1] if len(p) > 1 else "",
                    "records_per_hour": p[2] if len(p) > 2 else "",
                    "start_day_of_week": p[4] if len(p) > 4 else "",
                    "start": p[5] if len(p) > 5 else "",
                    "end": p[6] if len(p) > 6 else ""}
                continue
            if ln.split(",", 1)[0].isupper():
                continue  # other header record
            p = ln.split(",")
            if len(p) < 22 or not p[0].lstrip("-").isdigit():
                continue
            try:
                year = int(p[COL_YEAR]); month = int(p[COL_MONTH])
                day = int(p[COL_DAY]); hour = int(p[COL_HOUR])
                minute = int(p[COL_MINUTE])
            except ValueError:
                continue
            if not 1 <= hour <= 24:
                raise ValueError(f"{path.name}: EPW hour {hour} outside 1..24")
            if minute != 0 and not (allow_hour_end_minute and minute == 60):
                raise ValueError(
                    f"{path.name}: EPW minute {minute} != 0 "
                    "(sub-hourly source not supported by this adapter)")
            pt = EpwWeatherPoint(
                source_year=year, month=month, day=day, hour=hour,
                hour_index=hour - 1,
                dry_bulb_C=_f(p, COL_DRY_BULB),
                dew_point_C=_f(p, COL_DEW_POINT),
                relative_humidity_pct=_f(p, COL_RH),
                pressure_Pa=_f(p, COL_PRESSURE),
                ghi_W_m2=_f(p, COL_GHI),
                dni_W_m2=_f(p, COL_DNI),
                dhi_W_m2=_f(p, COL_DHI),
                wind_speed_m_s=_f(p, COL_WIND_SPEED),
                wind_direction_deg=_f(p, COL_WIND_DIR),
            )
            epw.cells[(month, day, hour - 1)] = pt
            epw.n_rows += 1
    return epw


def year_month_days(epw: EpwFile) -> dict[int, list[int]]:
    """month -> sorted list of days present (TMY stitched year)."""
    out: dict[int, set[int]] = {}
    for (m, d, _h) in epw.cells:
        out.setdefault(m, set()).add(d)
    return {m: sorted(v) for m, v in sorted(out.items())}
