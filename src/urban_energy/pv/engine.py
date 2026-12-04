"""Vectorized, fixed-standard-time PV generation for one building at a time."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from pvlib import atmosphere, irradiance, solarposition

from ..behavior.adapters.epw import parse_epw

SUITABLE_CLASSES = frozenset({3, 4, 5})
GROUND_ALBEDO = 0.25
STC_IRRADIANCE_W_M2 = 1000.0


@dataclass(frozen=True)
class RoofPlane:
    """Sonnendach plane with south-zero azimuth and Jan–Dec irradiation."""

    area_m2: float
    tilt_deg: float
    azimuth_deg: float
    suitability_class: int
    monthly_radiation: Sequence[float] | None = None  # kWh/m² per month


@dataclass(frozen=True)
class PreparedWeather:
    """Interval-start time axis and shared weather/solar geometry at daylight midpoints."""

    timestamps: pd.DatetimeIndex
    month_index: np.ndarray
    daylight: np.ndarray
    ghi: np.ndarray
    dni: np.ndarray
    dhi: np.ndarray
    apparent_zenith: np.ndarray
    solar_azimuth: np.ndarray
    dni_extra: np.ndarray
    relative_airmass: np.ndarray


def midpoint_solar_position(timestamps, latitude, longitude, elevation):
    """Compute apparent solar position at the midpoint of each hourly interval."""
    midpoints = timestamps + pd.Timedelta(minutes=30)
    return solarposition.get_solarposition(midpoints, latitude, longitude, altitude=elevation)


def prepare_weather(epw_path: str | Path, year: int) -> PreparedWeather:
    """Assign stitched EPW cells to a target year and compute midpoint geometry.

    The fixed UTC offset comes from EPW LOCATION. For a leap target year
    with no February 29 records, February 28 provides that day's radiation;
    solar geometry still uses February 29. Other gaps and partial leap days
    fail validation. The shared adapter expects the project's hourly EPW
    convention (hour field 1–24, minute field 0).
    """
    epw = parse_epw(epw_path)
    if epw.n_rows != len(epw.cells):
        raise ValueError(f"{epw.path}: duplicate EPW month/day/hour cells")
    if epw.data_periods.get("records_per_hour", "1") != "1":
        raise ValueError(f"{epw.path}: PV generation requires hourly EPW data")

    latitude, longitude, offset, elevation = (
        epw.location.get(field)
        for field in ("latitude", "longitude", "gmt_offset_h", "elevation_m")
    )
    location = np.asarray([latitude, longitude, offset, elevation], dtype=float)
    if (
        not np.isfinite(location).all()
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
        or not -24 < offset < 24
    ):
        raise ValueError(f"{epw.path}: invalid EPW LOCATION latitude, longitude, offset or elevation")

    std_tz = timezone(timedelta(hours=offset))
    timestamps = pd.date_range(
        datetime(year, 1, 1), datetime(year + 1, 1, 1),
        freq="h", inclusive="left", tz=std_tz, name="timestamp",
    )
    copy_leap_day = not any(month == 2 and day == 29 for month, day, _ in epw.cells)
    radiation = np.empty((len(timestamps), 3))
    for index, start in enumerate(timestamps):
        day = 28 if copy_leap_day and (start.month, start.day) == (2, 29) else start.day
        try:
            cell = epw.at(start.month, day, start.hour)
        except KeyError as exc:
            raise ValueError(f"{epw.path}: no EPW cell for {start.isoformat()}") from exc
        radiation[index] = (cell.ghi_W_m2, cell.dni_W_m2, cell.dhi_W_m2)
    invalid = (~np.isfinite(radiation) | (radiation < 0)).any(axis=1)
    if invalid.any():
        timestamp = timestamps[invalid][0]
        raise ValueError(f"{epw.path}: invalid or missing GHI/DNI/DHI at {timestamp.isoformat()}")

    midpoints = timestamps + pd.Timedelta(minutes=30)
    solar = midpoint_solar_position(timestamps, latitude, longitude, elevation)
    daylight = solar["apparent_zenith"].to_numpy() < 90.0
    apparent_zenith = solar["apparent_zenith"].to_numpy()[daylight]
    ghi, dni, dhi = radiation[daylight].T
    return PreparedWeather(
        timestamps=timestamps,
        month_index=timestamps.month.to_numpy() - 1,
        daylight=daylight,
        ghi=ghi,
        dni=dni,
        dhi=dhi,
        apparent_zenith=apparent_zenith,
        solar_azimuth=solar["azimuth"].to_numpy()[daylight],
        dni_extra=np.asarray(irradiance.get_extra_radiation(midpoints[daylight])),
        relative_airmass=atmosphere.get_relative_airmass(apparent_zenith),
    )


def _plane_irradiance(weather: PreparedWeather, roof: RoofPlane) -> np.ndarray:
    """Apply classic Perez sky diffuse, direct beam, and reflected GHI."""
    surface_azimuth = (roof.azimuth_deg + 180.0) % 360.0
    incidence = irradiance.aoi(
        roof.tilt_deg, surface_azimuth, weather.apparent_zenith, weather.solar_azimuth
    )
    # Perez uses a DNI/DHI ratio. Its sky contribution is zero when DHI is zero.
    diffuse = weather.dhi > 0.0
    sky_diffuse = np.zeros_like(weather.dhi)
    sky_diffuse[diffuse] = irradiance.perez(
        roof.tilt_deg, surface_azimuth,
        weather.dhi[diffuse], weather.dni[diffuse], weather.dni_extra[diffuse],
        weather.apparent_zenith[diffuse], weather.solar_azimuth[diffuse],
        weather.relative_airmass[diffuse],
    )
    ground_diffuse = irradiance.get_ground_diffuse(
        roof.tilt_deg, weather.ghi, albedo=GROUND_ALBEDO
    )
    total = np.zeros(len(weather.timestamps))
    total[weather.daylight] = irradiance.poa_components(
        incidence, weather.dni, sky_diffuse, ground_diffuse
    )["poa_global"]
    if not np.isfinite(total).all():
        raise ValueError("Perez transposition returned nonfinite plane-of-array irradiance")
    return total


def _calibrate_plane(
    weather: PreparedWeather, roof: RoofPlane, poa: np.ndarray
) -> np.ndarray:
    """Scale each month's hourly POA to the supplied long-term irradiation."""
    target = np.asarray(roof.monthly_radiation, dtype=float)
    if target.shape != (12,) or not np.isfinite(target).all() or (target < 0).any():
        raise ValueError("Each eligible roof needs 12 finite, nonnegative monthly irradiation values")
    modeled = np.bincount(weather.month_index, weights=poa, minlength=12) / 1000.0
    missing = (modeled == 0.0) & (target > 0.0)
    if missing.any():
        month = np.flatnonzero(missing)[0] + 1
        raise ValueError(f"Month {month} has positive roof irradiation target and zero modeled irradiation")
    scale = np.divide(target, modeled, out=np.zeros_like(target), where=modeled > 0.0)
    return poa * scale[weather.month_index]


def simulate_building(
    weather: PreparedWeather,
    roofs: Iterable[RoofPlane],
    *,
    active: bool,
    coverage_fraction: float | None = None,
    module_efficiency: float = 0.20,
    performance_ratio: float = 0.80,
    installed_kwp: float | None = None,
    calibrate_monthly: bool = False,
    activated_at: datetime | None = None,
) -> pd.DataFrame:
    """Return one-hour mean AC kW and AC kWh, indexed by local interval start.

    Assign DC capacity to classes 3–5 in proportion to their roof areas.
    Measured installed kWp determines effective module area even if it exceeds
    the suitable area. Otherwise, an explicit coverage fraction and module
    efficiency determine installed kWp at 1000 W/m². With a constant AC
    performance ratio, power is proportional to plane-of-array irradiance.
    When supplied, activation applies to interval starts, after any full-month
    calibration. Naive activation uses the EPW fixed local offset.
    """
    ac_kw = np.zeros(len(weather.timestamps))
    if not active:
        result = pd.DataFrame({"ac_kw": ac_kw, "ac_kwh": ac_kw}, index=weather.timestamps)
        result.attrs.update(
            installed_kwp=0.0, coverage_fraction=0.0,
            capacity_source="inactive", suitable_area_m2=None,
        )
        return result

    if not 0.0 < module_efficiency <= 1.0 or not 0.0 < performance_ratio <= 1.0:
        raise ValueError("Module efficiency and performance ratio must be in (0, 1]")
    eligible = []
    for roof in roofs:
        if roof.suitability_class not in (1, 2, 3, 4, 5):
            raise ValueError("Roof suitability class must be an integer from 1 to 5")
        if roof.suitability_class in SUITABLE_CLASSES:
            eligible.append(roof)
    if not eligible:
        raise ValueError("Active building requires eligible roof planes (suitability class 3, 4 or 5)")
    geometry = np.asarray(
        [(roof.area_m2, roof.tilt_deg, roof.azimuth_deg) for roof in eligible], dtype=float
    )
    area, tilt, azimuth = geometry.T
    if (
        not np.isfinite(geometry).all() or (area <= 0).any()
        or ((tilt < 0) | (tilt > 90)).any()
        or ((azimuth < -180) | (azimuth > 180)).any()
    ):
        raise ValueError("Eligible roofs require positive areas, tilt in [0, 90], and azimuth in [-180, 180]")
    suitable_area = float(area.sum())
    if not np.isfinite(suitable_area):
        raise ValueError("Total suitable roof area must be finite")

    if installed_kwp is None:
        if coverage_fraction is None or not 0.0 < coverage_fraction <= 1.0:
            raise ValueError("Active building without measured kWp requires coverage fraction in (0, 1]")
        installed_kwp = suitable_area * coverage_fraction * module_efficiency
        capacity_source = "roof_coverage"
    else:
        if not np.isfinite(installed_kwp) or installed_kwp <= 0.0:
            raise ValueError("Measured installed kWp must be finite and positive for an active building")
        coverage_fraction = installed_kwp / (suitable_area * module_efficiency)
        capacity_source = "measured"

    for roof, weight in zip(eligible, area / suitable_area, strict=True):
        poa = _plane_irradiance(weather, roof)
        if calibrate_monthly:
            poa = _calibrate_plane(weather, roof, poa)
        ac_kw += poa / STC_IRRADIANCE_W_M2 * (installed_kwp * weight * performance_ratio)

    if not np.isfinite(ac_kw).all():
        raise ValueError("Building PV generation is nonfinite; check the capacity and irradiation inputs")
    if activated_at is not None:
        activation = pd.Timestamp(activated_at)
        if pd.isna(activation):
            raise ValueError("Activation timestamp must be valid")
        if activation.tzinfo is None:
            activation = activation.tz_localize(weather.timestamps.tz)
        ac_kw[weather.timestamps < activation] = 0.0

    result = pd.DataFrame({"ac_kw": ac_kw, "ac_kwh": ac_kw}, index=weather.timestamps)
    result.attrs.update(
        installed_kwp=installed_kwp, coverage_fraction=coverage_fraction,
        capacity_source=capacity_source, suitable_area_m2=suitable_area,
    )
    return result
