"""Vertical facade irradiation and shading-adjusted solar apertures."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from numpy.typing import ArrayLike

from ..behavior.adapters.epw import parse_epw

FACADE_AZIMUTHS_DEG = {"N": 0.0, "E": 90.0, "S": 180.0, "W": 270.0}
DEFAULT_SHADING_FACTORS = {"Urban": 0.55, "Intermediate": 0.70, "Rural": 0.85}


def facade_irradiance_W_m2(
    ghi_W_m2: ArrayLike,
    dni_W_m2: ArrayLike,
    dhi_W_m2: ArrayLike,
    solar_zenith_deg: ArrayLike,
    solar_azimuth_deg: ArrayLike,
    facade_azimuth_deg: ArrayLike,
    *,
    albedo: float = 0.2,
) -> np.ndarray:
    """Beam plus isotropic sky and ground-reflected irradiance on a wall.

    Azimuths are clockwise from north. Inputs follow NumPy broadcasting.
    """
    if not 0.0 <= albedo <= 1.0:
        raise ValueError("albedo must be in [0, 1]")
    ghi, dni, dhi, zenith, sun, wall = (
        np.asarray(value, dtype=float) for value in (
            ghi_W_m2, dni_W_m2, dhi_W_m2, solar_zenith_deg,
            solar_azimuth_deg, facade_azimuth_deg,
        )
    )
    projection = np.sin(np.deg2rad(zenith)) * np.cos(np.deg2rad(sun - wall))
    beam = np.maximum(dni, 0.0) * np.maximum(projection, 0.0)
    return np.where(
        zenith < 90.0,
        beam + 0.5 * (np.maximum(dhi, 0.0) + albedo * np.maximum(ghi, 0.0)),
        0.0,
    )


def facade_irradiance_from_epw(
    epw_path: str | Path, *, year: int = 2000, albedo: float = 0.2,
):
    """Return N/E/S/W W/m² columns indexed by EPW hour starts.

    The optional PV dependencies supply solar position at interval midpoints.
    Stitched weather observations are assigned to the supplied calendar year
    and kept in EPW local standard time.
    """
    import pandas as pd
    from pvlib import solarposition

    epw = parse_epw(epw_path, allow_hour_end_minute=True)
    if not epw.cells or epw.n_rows != len(epw.cells) or epw.data_periods.get("records_per_hour", "1") != "1":
        raise ValueError("EPW must contain unique hourly cells")
    latitude, longitude, offset, elevation = (
        epw.location.get(field) for field in ("latitude", "longitude", "gmt_offset_h", "elevation_m")
    )
    if (not np.isfinite(np.asarray([latitude, longitude, offset, elevation], dtype=float)).all()
            or not -90 <= latitude <= 90 or not -180 <= longitude <= 180 or not -24 < offset < 24):
        raise ValueError("EPW contains an invalid or missing location")
    tz = timezone(timedelta(hours=offset))
    cells = [epw.cells[key] for key in sorted(epw.cells)]
    index = pd.DatetimeIndex(
        [datetime(year, cell.month, cell.day, cell.hour_index, tzinfo=tz) for cell in cells],
        name="timestamp",
    )
    radiation = np.asarray([(c.ghi_W_m2, c.dni_W_m2, c.dhi_W_m2) for c in cells], dtype=float)
    if not np.isfinite(radiation).all() or (radiation < 0.0).any():
        raise ValueError("EPW contains invalid or missing GHI/DNI/DHI")
    solar = solarposition.get_solarposition(
        index + pd.Timedelta(minutes=30), latitude, longitude, altitude=elevation,
    )
    ghi, dni, dhi = radiation.T
    values = facade_irradiance_W_m2(
        ghi[:, None], dni[:, None], dhi[:, None],
        solar["apparent_zenith"].to_numpy()[:, None], solar["azimuth"].to_numpy()[:, None],
        list(FACADE_AZIMUTHS_DEG.values()), albedo=albedo,
    )
    return pd.DataFrame(values, index=index, columns=FACADE_AZIMUTHS_DEG)


def household_solar_aperture_m2(
    qb_solar_gain_factor_signature_m2: float,
    area_m2: float,
    settlement_type: str = "Intermediate",
    *,
    shading_factor: float | None = None,
) -> float:
    """Effective aperture to multiply by unshaded incident irradiance."""
    if shading_factor is None:
        shading_factor = DEFAULT_SHADING_FACTORS[settlement_type.strip().title()]
    if not 0.0 <= shading_factor <= 1.0:
        raise ValueError("shading_factor must be in [0, 1]")
    if (not math.isfinite(qb_solar_gain_factor_signature_m2)
            or qb_solar_gain_factor_signature_m2 < 0.0
            or not math.isfinite(area_m2) or area_m2 <= 0.0):
        raise ValueError("the aperture signature must be nonnegative and the area positive")
    return qb_solar_gain_factor_signature_m2 * area_m2 * shading_factor


def calibrate_qbuildings_shading_factor(
    qbuildings_facade_irradiation: ArrayLike,
    unshaded_facade_irradiation: ArrayLike,
    *,
    weights: ArrayLike = 1.0,
) -> float:
    """Fit one transmission factor by the ratio of matched irradiation totals.

    Match facade, time period, and units. Weight by facade area for
    per-area irradiation, and by duration if the inputs are irradiances.
    Transmissions above unity are capped at unity.
    """
    qb = np.asarray(qbuildings_facade_irradiation, dtype=float)
    reference = np.asarray(unshaded_facade_irradiation, dtype=float)
    if qb.shape != reference.shape:
        raise ValueError("QBuildings and unshaded figures must describe the same facades and periods")
    weight = np.broadcast_to(np.asarray(weights, dtype=float), qb.shape)
    if any(not np.isfinite(v).all() or (v < 0.0).any() for v in (qb, reference, weight)):
        raise ValueError("irradiation and weights must be finite and nonnegative")
    total = np.sum(reference * weight)
    if total <= 0.0:
        raise ValueError("unshaded irradiation must have a positive weighted total")
    return float(min(1.0, np.sum(qb * weight) / total))
