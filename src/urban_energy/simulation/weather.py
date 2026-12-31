"""Time-varying weather for the M5 runner.

A ``WeatherProvider`` maps the authoritative sim clock
(``elapsed_s`` + ``scenario.calendar_start``) to one ``WeatherSlice`` per
committed interval — the same (t, dt) window the physics integrates over.

EPW semantics (delegates parsing to ``behavior.adapters.epw``):

- EPW is *local standard time* with no DST shift. The sim calendar is
  Europe/Zurich; the lookup uses the fixed standard-time offset declared by
  the EPW LOCATION record (or ``std_utc_offset_h`` in config) so a Zurich
  winter timestamp maps directly onto EPW cells. Daylight-saving calendar
  times are converted to standard time before lookup.
- TMY files stitch months from different source years; the calendar YEAR
  is ignored for the lookup ((month, day, hour_index) only) and the sim
  may wrap past Dec 31 into Jan 1 of the stitched year.
- Sub-hourly intervals: dry-bulb temperature and GHI are interval-means
  weighted by overlap with each EPW hour cell (energy-conserving).
- Missing cells (partial file, Feb 29 absent, sub-hourly source rows)
  raise ``EpwCoverageError`` — weather is never silently substituted.
- Solar: EPW GHI (W/m2) is emitted as ``WeatherSlice.solar_gain_W`` when
  every household declares ``solar_aperture_factor`` (effective m2);
  ``solar: off`` emits 0 explicitly. A household without an aperture
  factor in GHI mode is a config error, not a silent scale bug.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..behavior.adapters.epw import EpwFile, parse_epw
from ..contracts import ScenarioConfig
from ..thermal.backend import WeatherSlice


class EpwCoverageError(RuntimeError):
    """EPW data does not cover the requested sim interval."""


@dataclass
class _CellSpan:
    """Overlap (seconds) of one EPW hour cell with the query interval."""
    weight_s: float
    dry_bulb_C: float
    ghi_W_m2: float


class ConstantWeatherProvider:
    """Declared constant weather (fixture semantics, provenance-tagged)."""

    def __init__(self, weather_slice: WeatherSlice) -> None:
        self._slice = weather_slice

    def slice_at(self, elapsed_s: int, dt_s: int) -> WeatherSlice:
        return self._slice

    def snapshot(self) -> dict:
        return {"kind": "constant"}

    def describe(self) -> dict:
        return {"kind": "constant",
                "outdoor_temperature_C": self._slice.outdoor_temperature_C,
                "solar_gain_W": self._slice.solar_gain_W}


class EpwWeatherProvider:
    """EPW-backed provider; see module docstring for declared semantics."""

    def __init__(
        self,
        epw: EpwFile,
        calendar_start_iso: str | None,
        *,
        std_utc_offset_h: float | None = None,
        calendar_start_dt: datetime | None = None,
        emit_ghi: bool = True,
        provenance: str | None = None,
        identity_path: str | None = None,
    ) -> None:
        self._epw = epw
        self._identity_path = identity_path or epw.path
        self._emit_ghi = emit_ghi
        offset = std_utc_offset_h
        if offset is None:
            loc_off = (epw.location or {}).get("gmt_offset_h")
            offset = float(loc_off) if loc_off is not None else 1.0
        self._std_tz = timezone(timedelta(hours=offset))
        if calendar_start_dt is not None:
            if calendar_start_dt.tzinfo is None:
                raise ValueError(
                    "calendar_start_dt must be timezone-aware — the "
                    "coordinator resolves the single authoritative anchor")
            self._start = calendar_start_dt.astimezone(self._std_tz)
        else:
            self._start = self._parse_start(calendar_start_iso)
        self._provenance = provenance or f"epw:{Path(epw.path).name}"
        # loaded-input identity, frozen at load: describe() must report what
        # was actually parsed, not re-read a file that may change mid-run
        self._sha256 = hashlib.sha256(Path(epw.path).read_bytes()).hexdigest()

    def _parse_start(self, iso: str | None) -> datetime:
        if not iso:
            # declared default: start at TMY Jan 1 00:00 standard time
            return datetime(2000, 1, 1, 0, 0, tzinfo=self._std_tz)
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=self._std_tz)
        # convert the (possibly DST) calendar time to standard time
        return dt.astimezone(self._std_tz)

    def _cells(self, t0_std: datetime, t1_std: datetime) -> list[_CellSpan]:
        """Weighted overlap of [t0_std, t1_std) with EPW hour cells."""
        spans: list[_CellSpan] = []
        cursor = t0_std
        while cursor < t1_std:
            hour_end = cursor.replace(minute=0, second=0, microsecond=0) \
                + timedelta(hours=1)
            seg_end = min(hour_end, t1_std)
            try:
                pt = self._epw.at(cursor.month, cursor.day, cursor.hour)
            except KeyError as e:
                raise EpwCoverageError(
                    f"{self._provenance}: no EPW cell for "
                    f"{cursor.month:02d}-{cursor.day:02d} hour_index="
                    f"{cursor.hour} (sim standard time; TMY stitched year, "
                    "Feb 29 or partial-file gaps are not substituted)"
                ) from e
            ghi = pt.ghi_W_m2 if self._emit_ghi else 0.0
            if pt.dry_bulb_C is None or ghi is None:
                raise EpwCoverageError(
                    f"{self._provenance}: EPW cell {pt.month:02d}-{pt.day:02d} "
                    f"hour_index={pt.hour_index} holds a missing-data sentinel "
                    f"(dry_bulb={pt.dry_bulb_C}, ghi={pt.ghi_W_m2}) — "
                    "missing weather is not substituted")
            spans.append(_CellSpan(
                weight_s=(seg_end - cursor).total_seconds(),
                dry_bulb_C=pt.dry_bulb_C,
                ghi_W_m2=ghi))
            cursor = seg_end
        return spans

    def slice_at(self, elapsed_s: int, dt_s: int) -> WeatherSlice:
        if dt_s <= 0:
            raise ValueError(f"dt_s must be > 0, got {dt_s}")
        t0 = self._start + timedelta(seconds=elapsed_s)
        t1 = t0 + timedelta(seconds=dt_s)
        spans = self._cells(t0, t1)
        tot = sum(s.weight_s for s in spans)
        tdb = sum(s.dry_bulb_C * s.weight_s for s in spans) / tot
        ghi = sum(s.ghi_W_m2 * s.weight_s for s in spans) / tot
        return WeatherSlice(
            outdoor_temperature_C=tdb,
            solar_gain_W=ghi if self._emit_ghi else 0.0,
            provenance=(
                f"{self._provenance}|std:{t0.month:02d}-{t0.day:02d}T"
                f"{t0.hour:02d}+{dt_s}s|cells:{len(spans)}"),
        )

    def snapshot(self) -> dict:
        return {"kind": "epw", "provenance": self._provenance}

    def describe(self) -> dict:
        return {"kind": "epw", "path": self._identity_path,
                "location": self._epw.location,
                "n_rows": self._epw.n_rows,
                "std_utc_offset_h": self._std_tz.utcoffset(
                    None).total_seconds() / 3600.0,
                "emit_ghi": self._emit_ghi,
                "sha256": self._sha256}


def make_weather_provider(
    scenario: ScenarioConfig,
    wiring: dict,
    config_dir,
    repo_root,
    household_overrides: dict | None = None,
    thermal_params: Any | None = None,
    calendar_start_dt: datetime | None = None,
) -> Any:
    """Build the run's WeatherProvider.

    ``calendar_start_dt``: the coordinator's single aware anchor. When
    provided it overrides ``scenario.calendar_start`` interpretation so a
    naive (DST-bearing) declared start cannot be reinterpreted as fixed
    standard time here (R3-05).

    ``scenario.weather.epw_path`` set → EPW mode (time-varying). Otherwise a
    declared constant slice. ``closed_loop.weather:`` may hold:

    - ``solar``: ``ghi_times_aperture`` (default for EPW; every household
      must declare ``solar_aperture_factor`` via household_overrides or
      scenario household overrides) or ``off``.
    - ``std_utc_offset_h``: override the LOCATION-derived standard offset.
    """
    from ..config import resolve_path

    w = scenario.weather
    wspec = dict((wiring or {}).get("weather") or {})
    if w.epw_path:
        path = Path(resolve_path(w.epw_path, config_dir, repo_root))
        if not path.exists():
            raise FileNotFoundError(
                f"scenario.weather.epw_path does not exist: {path}")
        solar = wspec.get("solar", "ghi_times_aperture")
        if solar == "ghi_times_aperture":
            import math
            # aperture is validated on the MERGED params (scenario-mapped or
            # wiring overrides), not only the raw overrides dict
            hhparams = getattr(thermal_params, "households", None) or {}
            missing: list[str] = []
            invalid: list[str] = []
            for h in scenario.households:
                ov = dict(
                    (household_overrides or {}).get(h.household_id, {}))
                if "solar_aperture_factor" not in ov:
                    hp = hhparams.get(h.household_id)
                    if hp is not None:
                        ov["solar_aperture_factor"] = hp.solar_aperture_factor
                v = ov.get("solar_aperture_factor")
                if v is None:
                    missing.append(h.household_id)
                elif not (math.isfinite(v) and v >= 0):
                    invalid.append(f"{h.household_id}={v}")
            if invalid:
                raise ValueError(
                    "solar_aperture_factor must be finite and >= 0 "
                    "(0 = declared no-aperture is valid): " + ", ".join(invalid))
            if missing:
                raise ValueError(
                    "EPW weather emits GHI (W/m2) as solar_gain_W; these "
                    "households lack a solar_aperture_factor (effective m2) "
                    "so the scale would be wrong: "
                    f"{missing}. Declare solar_aperture_factor in "
                    "closed_loop.household_overrides or set "
                    "closed_loop.weather.solar: off")
        elif solar != "off":
            raise ValueError(
                f"closed_loop.weather.solar {solar!r} unknown; "
                "supported: ghi_times_aperture, off")
        epw = parse_epw(path)
        return EpwWeatherProvider(
            epw, scenario.calendar_start,
            std_utc_offset_h=wspec.get("std_utc_offset_h"),
            calendar_start_dt=calendar_start_dt,
            emit_ghi=(solar == "ghi_times_aperture"),
            identity_path=w.epw_path if wspec.get("portable") else None,
            provenance=f"epw:{path.name}"
                       f"|sha256:{hashlib.sha256(path.read_bytes()).hexdigest()[:12]}")
    if w.outdoor_temperature_C is None and not wspec:
        raise ValueError(
            "scenario.weather has neither epw_path nor outdoor_temperature_C "
            "— weather must be declared, not assumed")
    return ConstantWeatherProvider(WeatherSlice(
        outdoor_temperature_C=w.outdoor_temperature_C or 0.0,
        solar_gain_W=w.solar_gain_W or 0.0,
        provenance=w.source or "scenario_constant"))
