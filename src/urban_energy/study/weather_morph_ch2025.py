"""Morph Lausanne TMYx hourly weather with paired CH2025 Pully GWL2.5 signals."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import pandas as pd

from ..behavior.adapters.epw import (
    COL_DAY, COL_DHI, COL_DNI, COL_DRY_BULB, COL_DEW_POINT, COL_GHI, COL_HOUR,
    COL_MONTH, COL_RH, COL_WIND_SPEED,
)
from ..thermal.solar_gains import facade_irradiance_from_epw

YEAR = 2025
DAYS_PER_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
CH2025_DIR = Path("data/local/derived/ch2025_puy")
SOURCE_EPW = Path("data/local/raw/weather/CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw")
STUDY_DIR = Path("outputs/lausanne_480_study_2026-11-29")
PV_SITE_PACKAGES = (
    Path(__file__).resolve().parents[3]
    / "outputs/pv_standalone_runtime/.venv/lib/python3.12/site-packages"
)
MORPHED_EPW = "lausanne_ch2025_puy_gwl2p5.epw"
MORPHED_SOLAR = "lausanne_solar_ch2025_gwl2p5_8760h.csv"
MORPH_SUMMARY = "ch2025_puy_gwl2p5_morph_summary.json"

VARIABLES = ("tas", "tasmax", "tasmin", "rsds", "hurs", "sfcwind", "pr")
RATIO_VARIABLES = {"rsds", "sfcwind", "pr"}
SEASONS = {"Annual": tuple(range(1, 13)), "DJF": (12, 1, 2), "JJA": (6, 7, 8)}
REFERENCE_MEDIANS = {
    "Annual": (2.126749, 2.285452, 1.980392, 1.001084, -0.852231, 0.995369, 1.033169),
    "DJF": (1.831212, 1.992352, 1.719867, 0.956757, 0.480370, 0.984842, 1.153447),
    "JJA": (2.594635, 2.788488, 2.395707, 1.024497, -3.576051, 1.001077, 0.865404),
}
PV_PLANES = {"south": ((30, 0),), "ew": ((25, -90), (25, 90)), "sw": ((32, 25),)}
PV_COLUMNS = tuple(f"pv_kw_per_kwp_{orientation}" for orientation in PV_PLANES)
FACADE_COLUMNS = tuple(f"facade_{side}_w_m2" for side in "NESW")
SOLAR_COLUMNS = (*PV_COLUMNS, *FACADE_COLUMNS, "facade_mean_w_m2")
COL_PRECIPITATION = 33
MORPH_COLUMNS = (
    COL_DRY_BULB, COL_DEW_POINT, COL_RH, COL_GHI, COL_DNI, COL_DHI,
    COL_WIND_SPEED, COL_PRECIPITATION,
)


def read_ch2025_csv(path: Path) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Return the month index and each model chain's daily values."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for line in stream:
            if line.startswith("DATE;"):
                header = next(csv.reader([line], delimiter=";"))
                if len(set(header)) != len(header):
                    raise ValueError(f"{path}: duplicate chain names")
                rows = [row for row in csv.reader(stream, delimiter=";") if row]
                break
        else:
            raise ValueError(f"{path}: no DATE; header")
    months = []
    values = []
    for date, *chains in rows:
        parts = date.split("-")
        if ([len(part) for part in parts] != [4, 2, 2] or not all(part.isdecimal() for part in parts)
                or len(chains) != len(header) - 1):
            raise ValueError(f"{path}: malformed CH2025 row at {date}")
        _, month, day = map(int, parts)
        if not 1 <= month <= 12 or not 1 <= day <= DAYS_PER_MONTH[month - 1]:
            raise ValueError(f"{path}: invalid CH2025 365-day date {date}")
        months.append(month)
        values.append([np.nan if value == "NA" else float(value) for value in chains])
    if not values:
        raise ValueError(f"{path}: no daily records")
    return np.array(months), dict(zip(header[1:], np.array(values).T, strict=True))


def climate_signals(directory: Path) -> dict:
    """Calculate each chain's paired change before taking the ensemble median."""
    monthly = {str(month): {} for month in range(1, 13)}
    seasonal = {period: {} for period in SEASONS}
    periods = {str(month): (month,) for month in range(1, 13)} | SEASONS
    counts = {}
    for variable in VARIABLES:
        (ref_month, ref), (future_month, future) = (
            read_ch2025_csv(directory / f"ogd-climate-scenarios-ch2025_puy_{variable}_{period}.csv")
            for period in ("ref91-20", "gwl2.5")
        )
        chains = sorted(ref.keys() & future.keys())
        counts[variable] = len(chains)
        if not chains:
            raise ValueError(f"{variable}: no matched CH2025 chains")
        for period, months in periods.items():
            ref_mask = np.isin(ref_month, months)
            future_mask = np.isin(future_month, months)
            ref_mean = np.array([np.nanmean(ref[chain][ref_mask]) for chain in chains])
            future_mean = np.array([np.nanmean(future[chain][future_mask]) for chain in chains])
            changes = future_mean / ref_mean if variable in RATIO_VARIABLES else future_mean - ref_mean
            if not np.isfinite(changes).all():
                raise ValueError(f"{variable} {period}: undefined paired change")
            (monthly if period in monthly else seasonal)[period][variable] = float(np.median(changes))
    return {"matched_chain_counts": counts, "monthly": monthly, "seasonal": seasonal}


def verify_climate_signals(signals: dict) -> None:
    expected_counts = {variable: 21 if variable == "hurs" else 26 for variable in VARIABLES}
    if signals["matched_chain_counts"] != expected_counts:
        raise ValueError("CH2025 chain counts differ from the verified Pully ensemble")
    for period, expected in REFERENCE_MEDIANS.items():
        actual = [signals["seasonal"][period][variable] for variable in VARIABLES]
        if not np.allclose(actual, expected, atol=5.1e-7, rtol=0):
            raise ValueError(f"{period} CH2025 medians differ from the verified Pully ensemble: {actual}")


def _ensure_pvlib(site_packages: Path) -> None:
    try:
        import pvlib  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name != "pvlib" or not site_packages.is_dir():
            raise
        sys.path.append(str(site_packages.resolve()))


def morph_dry_bulb(temperature, days, signal):
    """Shift the monthly hourly mean and stretch the mean daily diurnal range."""
    daily_range = np.mean([np.ptp(temperature[days == day]) for day in np.unique(days)])
    if not daily_range > 0:
        raise ValueError("Belcher morph requires a positive mean daily range")
    stretch = (signal["tasmax"] - signal["tasmin"]) / daily_range
    if not 1 + stretch > 0:
        raise ValueError("Belcher morph requires a positive daily range scaling factor")
    return temperature + signal["tas"] + stretch * (temperature - temperature.mean())


def dew_point(temperature, relative_humidity):
    """Magnus dew point in °C from dry bulb in °C and relative humidity in percent."""
    a, b = 17.625, 243.04
    gamma = np.log(relative_humidity / 100) + a * temperature / (b + temperature)
    return np.where(relative_humidity == 100, temperature, b * gamma / (a - gamma))


def morph_radiation(ghi, dni, cosine, ratio):
    """Scale GHI and partition it into direct and diffuse radiation with closure."""
    lit = (cosine > 0) & (ghi > 0)
    global_horizontal = np.where(lit, ratio * ghi, 0.0)
    direct_normal = np.zeros_like(global_horizontal)
    scaled_dni = ratio * np.maximum(dni, 0)
    direct_normal[lit] = np.minimum(
        scaled_dni[lit], global_horizontal[lit] / cosine[lit],
    )
    diffuse_horizontal = np.maximum(global_horizontal - cosine * direct_normal, 0.0)
    return global_horizontal, direct_normal, diffuse_horizontal


def _hottest_week(temperature, timestamps):
    daily = temperature.reshape(-1, 24).mean(axis=1)
    hottest = int(np.convolve(daily, np.ones(7), mode="valid").argmax())
    return {
        "start_date": timestamps[24 * hottest].date().isoformat(),
        "mean_outdoor_C": float(daily[hottest:hottest + 7].mean()),
    }


def morph_epw(source: Path, target: Path, monthly: dict, *, pv_site_packages: Path = PV_SITE_PACKAGES) -> dict:
    """Morph a complete Lausanne EPW and return verification metrics."""
    _ensure_pvlib(pv_site_packages)
    import pandas as pd

    from ..pv.engine import midpoint_solar_position

    if source.resolve() == target.resolve() or (target.exists() and target.samefile(source)):
        raise ValueError("The morphed EPW must use a different path from the source")
    with source.open(encoding="utf-8", newline="") as stream:
        headers = [stream.readline() for _ in range(8)]
        lines = stream.readlines()
    rows = [line.rstrip("\r\n").split(",") for line in lines]
    if len(rows) != 8760 or any(len(row) != 35 for row in rows):
        raise ValueError(f"{source}: expected 8,760 hourly EPW rows with 35 columns")
    location = next(csv.reader([headers[0]]))
    latitude, longitude, offset, elevation = map(float, location[6:10])
    if offset != 1.0:
        raise ValueError(f"{source}: expected the Lausanne fixed UTC+01 clock")
    tz = timezone(timedelta(hours=offset))
    stamps = pd.DatetimeIndex([
        pd.Timestamp(YEAR, int(row[COL_MONTH]), int(row[COL_DAY]), int(row[COL_HOUR]) - 1, tz=tz)
        for row in rows
    ])
    year_hours = pd.date_range(f"{YEAR}-01-01", periods=8760, freq="h", tz=tz)
    if not stamps.sort_values().equals(year_hours):
        raise ValueError(f"{source}: incomplete or duplicate EPW hourly keys")
    zenith = midpoint_solar_position(stamps, latitude, longitude, elevation)["apparent_zenith"].to_numpy()
    cosine = np.where(zenith < 90, np.cos(np.deg2rad(zenith)), 0.0)
    source_values = np.array([[float(row[column]) for column in MORPH_COLUMNS] for row in rows])
    if not np.isfinite(source_values).all():
        raise ValueError(f"{source}: invalid weather values")

    temp, _, rh, ghi, dni, _, wind, rain = source_values.T
    month = stamps.month.to_numpy()
    morphed_temp = np.empty_like(temp)
    day = stamps.day.to_numpy()
    for key in range(1, 13):
        mask = month == key
        morphed_temp[mask] = morph_dry_bulb(temp[mask], day[mask], monthly[str(key)])

    def hourly(variable):
        return np.array([monthly[str(m)][variable] for m in month])

    morphed_rh = np.clip(rh + hourly("hurs"), 1.0, 100.0)
    # Python's float representation round-trips, so Magnus uses the encoded inputs.
    morphed_dew = dew_point(morphed_temp, morphed_rh)
    morphed_ghi, morphed_dni, morphed_dhi = morph_radiation(ghi, dni, cosine, hourly("rsds"))
    values = np.column_stack((
        morphed_temp, morphed_dew, morphed_rh, morphed_ghi, morphed_dni, morphed_dhi,
        np.maximum(wind * hourly("sfcwind"), 0.0), np.maximum(rain * hourly("pr"), 0.0),
    ))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as stream:
        stream.writelines(headers)
        for row, line, data in zip(rows, lines, values, strict=True):
            for column, value in zip(MORPH_COLUMNS, data, strict=True):
                row[column] = str(float(value))
            stream.write(",".join(row) + line[len(line.rstrip("\r\n")):])

    order = stamps.argsort()
    original_week = _hottest_week(temp[order], year_hours)
    morphed_week = _hottest_week(morphed_temp[order], year_hours)
    return {
        "hourly_rows": len(rows),
        "utc_offset_hours": offset,
        "nighttime_nonzero_radiation_rows": int(np.any(values[cosine == 0, 3:6] != 0, axis=1).sum()),
        "max_horizontal_radiation_closure_error_Wh_m2": float(
            np.max(np.abs(morphed_ghi - cosine * morphed_dni - morphed_dhi))
        ),
        "summer_hottest_week": {
            "original": original_week,
            "morphed": morphed_week,
            "mean_outdoor_jump_C": morphed_week["mean_outdoor_C"] - original_week["mean_outdoor_C"],
        },
    }


def solar_profiles(epw: Path, *, pv_site_packages: Path = PV_SITE_PACKAGES) -> pd.DataFrame:
    """Generate the 2025 regional study's PV and vertical façade profiles."""
    _ensure_pvlib(pv_site_packages)
    import pandas as pd

    from ..pv.engine import RoofPlane, prepare_weather, simulate_building

    weather = prepare_weather(epw, YEAR)
    facade = facade_irradiance_from_epw(epw, year=YEAR, albedo=0.2)
    if not weather.timestamps.equals(facade.index):
        raise ValueError("PV and facade timestamps differ")
    output = pd.DataFrame(index=weather.timestamps)
    for column, geometry in zip(PV_COLUMNS, PV_PLANES.values(), strict=True):
        planes = [RoofPlane(1.0, tilt, azimuth, 5) for tilt, azimuth in geometry]
        output[column] = simulate_building(
            weather, planes, active=True, installed_kwp=1.0, performance_ratio=0.80,
        )["ac_kw"]
    output[list(FACADE_COLUMNS)] = facade
    output["facade_mean_w_m2"] = facade.mean(axis=1)
    return output


def verify_solar_parity(profiles: pd.DataFrame, reference: Path) -> float:
    with reference.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        rows = list(reader)
    if (len(rows) != 8760 or reader.fieldnames != ["timestamp", *SOLAR_COLUMNS]
            or profiles.index.astype(str).tolist() != [row["timestamp"] for row in rows]):
        raise ValueError("Generated and reference solar CSV timestamps or schema differ")
    expected = np.array([[float(row[column]) for column in SOLAR_COLUMNS] for row in rows])
    errors = np.abs(profiles.loc[:, list(SOLAR_COLUMNS)].to_numpy() - expected)
    error = float(errors.max())
    if not error <= 1e-12:
        raise ValueError(f"Unmorphed solar parity failed, max absolute error {error:.17g}")
    return error


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch2025-dir", type=Path, default=CH2025_DIR)
    parser.add_argument("--epw", type=Path, default=SOURCE_EPW)
    parser.add_argument("--reference-solar-csv", type=Path, default=STUDY_DIR / "lausanne_solar_8760h.csv")
    parser.add_argument("--output-dir", type=Path, default=STUDY_DIR / "scenario_2pct_wfh")
    parser.add_argument("--pv-site-packages", type=Path, default=PV_SITE_PACKAGES)
    args = parser.parse_args(argv)

    signals = climate_signals(args.ch2025_dir)
    verify_climate_signals(signals)
    original_solar = solar_profiles(args.epw, pv_site_packages=args.pv_site_packages)
    parity = verify_solar_parity(original_solar, args.reference_solar_csv)
    output_epw = args.output_dir / MORPHED_EPW
    verification = morph_epw(
        args.epw, output_epw, signals["monthly"], pv_site_packages=args.pv_site_packages,
    )
    solar = solar_profiles(output_epw, pv_site_packages=args.pv_site_packages)
    solar.to_csv(args.output_dir / MORPHED_SOLAR)
    summary = {
        "station": {"name": "Pully", "abbreviation": "PUY", "latitude": 46.5123,
                    "longitude": 6.6675, "elevation_m": 455.61},
        "doi": "10.18751/climate/scenarios/ch2025/data/1.0/",
        "gwl": "GWL2.5",
        "calibration_reference": "ref91-20",
        "tmyx_reference_period": "1987-2001 selected months morphed with GWL2.5 vs ref91-20 signals",
        "source_epw": str(args.epw),
        "aggregation": "Unweighted median of paired model-chain changes in daily means",
        "signal_units": {**dict.fromkeys(("tas", "tasmax", "tasmin"), "degC difference"),
                         "hurs": "percentage-point difference", **dict.fromkeys(sorted(RATIO_VARIABLES), "ratio")},
        **signals,
        "verification": {**verification, "unmorphed_solar_max_abs_error": parity},
    }
    (args.output_dir / MORPH_SUMMARY).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote morphed EPW, solar CSV and summary to {args.output_dir}. Unmorphed solar error: {parity:g}")


if __name__ == "__main__":
    main()
