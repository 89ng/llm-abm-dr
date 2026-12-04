from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from urban_energy.study import weather_morph_ch2025 as morph


ROOT = Path(__file__).resolve().parents[2]


def test_ch2025_csv_parses_metadata_model_names_and_missing_values(tmp_path):
    path = tmp_path / "daily.csv"
    path.write_text(
        "TITLE;Pully\nCALENDAR;365_day\n\nDATE;chain-b;chain-a\n"
        "0001-01-01;NA;2.5\n0030-12-31;-1.5;12.5\n",
        encoding="utf-8",
    )
    months, values = morph.read_ch2025_csv(path)
    np.testing.assert_array_equal(months, [1, 12])
    assert list(values) == ["chain-b", "chain-a"]
    np.testing.assert_array_equal(values["chain-b"], [np.nan, -1.5])
    np.testing.assert_array_equal(values["chain-a"], [2.5, 12.5])


@pytest.fixture(scope="module")
def morphed_weather(tmp_path_factory):
    signals = morph.climate_signals(ROOT / morph.CH2025_DIR)
    morph.verify_climate_signals(signals)
    source = ROOT / morph.SOURCE_EPW
    output = tmp_path_factory.mktemp("morphed-epw") / "morphed.epw"
    verification = morph.morph_epw(source, output, signals["monthly"])
    original_lines = source.read_bytes().splitlines(keepends=True)
    morphed_lines = output.read_bytes().splitlines(keepends=True)
    assert original_lines[:8] == morphed_lines[:8]
    original, morphed = [
        np.array([row.decode().strip().split(",") for row in lines[8:]])
        for lines in (original_lines, morphed_lines)
    ]
    assert original.shape == morphed.shape == (8760, 35)
    untouched = sorted(set(range(35)) - set(morph.MORPH_COLUMNS))
    np.testing.assert_array_equal(original[:, untouched], morphed[:, untouched])
    return original, morphed, output, signals["monthly"], verification


def test_belcher_monthly_mean_and_daily_range(morphed_weather):
    original, morphed, _, monthly, verification = morphed_weather
    months = original[:, 1].astype(int)
    base, shifted = (rows[:, 6].astype(float) for rows in (original, morphed))
    for month in range(1, 13):
        signal = monthly[str(month)]
        mask = months == month
        assert shifted[mask].mean() - base[mask].mean() == pytest.approx(signal["tas"], abs=1e-12)
        original_range, morphed_range = (
            np.ptp(data[mask].reshape(-1, 24), axis=1).mean() for data in (base, shifted)
        )
        assert morphed_range - original_range == pytest.approx(signal["tasmax"] - signal["tasmin"], abs=1e-12)
    week = verification["summer_hottest_week"]
    assert week["original"]["start_date"] == week["morphed"]["start_date"] == "2025-08-07"
    assert week["original"]["mean_outdoor_C"] == pytest.approx(22.8381, abs=5e-5)
    assert week["morphed"]["mean_outdoor_C"] == pytest.approx(26.1579, abs=5e-5)


def test_belcher_requires_positive_range_and_stretch():
    with pytest.raises(ValueError, match="positive mean daily range"):
        morph.morph_dry_bulb(np.array([10, 10]), np.array([1, 1]), {"tas": 1, "tasmax": 0, "tasmin": 1})
    with pytest.raises(ValueError, match="positive daily range scaling"):
        morph.morph_dry_bulb(np.array([9, 10]), np.array([1, 1]), {"tas": 1, "tasmax": 0, "tasmin": 1})


def test_serialized_relative_humidity_and_dew_point_close(morphed_weather):
    original, morphed, _, monthly, _ = morphed_weather
    temp, dew, relative_humidity = morphed[:, 6:9].astype(float).T
    delta = np.array([monthly[str(int(month))]["hurs"] for month in original[:, 1]])
    np.testing.assert_array_equal(relative_humidity, np.clip(original[:, 8].astype(float) + delta, 1, 100))
    reconstructed = 100 * np.exp(17.625 * (dew / (243.04 + dew) - temp / (243.04 + temp)))
    np.testing.assert_allclose(reconstructed, relative_humidity, atol=1e-12, rtol=0)
    saturated = relative_humidity == 100
    assert saturated.any()
    np.testing.assert_array_equal(dew[saturated], temp[saturated])


def test_serialized_nighttime_zeros_and_horizontal_radiation_closure(morphed_weather):
    original, morphed, output, monthly, _ = morphed_weather
    from urban_energy.pv.engine import prepare_weather

    prepared = prepare_weather(output, 2025)
    assert prepared.timestamps[0].utcoffset() == timedelta(hours=1)
    ghi, dni, dhi = morphed[:, 13:16].astype(float).T
    original_ghi, original_dni = original[:, 13:15].astype(float).T
    np.testing.assert_array_equal(morphed[~prepared.daylight | (original_ghi <= 0), 13:16].astype(float), 0)
    assert (morphed[:, 13:16].astype(float) >= 0).all()
    cosine = np.cos(np.deg2rad(prepared.apparent_zenith))
    lit = prepared.daylight
    ratio = np.array([monthly[str(int(month))]["rsds"] for month in original[lit, 1]])
    np.testing.assert_allclose(ghi[lit], ratio * np.maximum(original_ghi[lit], 0), atol=1e-12, rtol=0)
    expected_dni = np.minimum(ratio * np.maximum(original_dni[lit], 0), ghi[lit] / cosine)
    np.testing.assert_allclose(dni[lit], expected_dni, atol=1e-12, rtol=0)
    np.testing.assert_allclose(ghi[lit], cosine * dni[lit] + dhi[lit], atol=1e-12, rtol=0)


def test_solar_generator_exactly_matches_unmorphed_tmyx():
    profiles = morph.solar_profiles(ROOT / morph.SOURCE_EPW)
    assert tuple(profiles.columns) == morph.SOLAR_COLUMNS
    assert morph.verify_solar_parity(profiles, ROOT / morph.STUDY_DIR / "lausanne_solar_8760h.csv") == 0.0
