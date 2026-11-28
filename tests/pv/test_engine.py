"""Regression checks for the hourly PV physics and EPW time convention."""

from dataclasses import replace
from datetime import datetime, timedelta

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pvlib")

from urban_energy.pv import RoofPlane, prepare_weather, simulate_building


def _write_epw(path, *, year=2025, leap_day=True, partial_leap_day=False):
    day = datetime(year, 1, 1)
    with path.open("w", encoding="utf-8") as epw:
        epw.write("LOCATION,Synthetic Lausanne,VD,CHE,Synthetic,,46.52,6.63,1,550\n")
        epw.write("DATA PERIODS,1,1,Data,Wednesday,1/1,12/31\n")
        while day.year == year:
            is_leap_day = (day.month, day.day) == (2, 29)
            if not is_leap_day or leap_day:
                hours = 23 if is_leap_day and partial_leap_day else 24
                ghi = 620 if is_leap_day else 560
                # Exercise classic Perez and the zero-DHI branch in daylight.
                for hour in range(1, hours + 1):
                    dhi = 70 if hour % 2 else 0
                    epw.write(
                        f"{day.year},{day.month},{day.day},{hour},0,,"
                        f"15,10,60,95000,0,0,0,{ghi},800,{dhi},0,0,0,0,0,0\n"
                    )
            day += timedelta(days=1)
    return path


@pytest.fixture(scope="module")
def weather(tmp_path_factory):
    epw = _write_epw(tmp_path_factory.mktemp("weather") / "synthetic.epw")
    return prepare_weather(epw, 2025)


def test_south_zero_azimuth_maps_east_and_west_correctly(weather):
    east = RoofPlane(25.0, 45.0, -90.0, 3)
    west = RoofPlane(25.0, 45.0, 90.0, 5)
    east_output = simulate_building(weather, [east], active=True, coverage_fraction=1.0)
    west_output = simulate_building(weather, [west], active=True, coverage_fraction=1.0)
    morning = pd.Timestamp("2025-06-21T08:00:00+01:00")
    afternoon = pd.Timestamp("2025-06-21T16:00:00+01:00")
    assert east_output.loc[morning, "ac_kw"] > west_output.loc[morning, "ac_kw"]
    assert east_output.loc[afternoon, "ac_kw"] < west_output.loc[afternoon, "ac_kw"]
    assert len(east_output) == 8760
    assert east_output.index[0].isoformat() == "2025-01-01T00:00:00+01:00"
    assert np.isfinite(east_output["ac_kw"]).all()
    assert east_output.loc[~weather.daylight, "ac_kw"].eq(0.0).all()
    np.testing.assert_array_equal(east_output["ac_kw"], east_output["ac_kwh"])


def test_assumed_area_and_measured_capacity_scale_independently(weather):
    east = RoofPlane(25.0, 45.0, -90.0, 3)
    west = RoofPlane(75.0, 45.0, 90.0, 4)
    unsuitable = RoofPlane(900.0, 10.0, 0.0, 2)
    assumed = simulate_building(weather, [east, west, unsuitable], active=True, coverage_fraction=0.5)
    assert assumed.attrs["installed_kwp"] == pytest.approx(10.0)
    assert assumed.attrs["suitable_area_m2"] == pytest.approx(100.0)
    assert assumed.attrs["capacity_source"] == "roof_coverage"

    measured = simulate_building(
        weather, [east, west], active=True, installed_kwp=30.0, coverage_fraction=0.1
    )
    measured_other_efficiency = simulate_building(
        weather, [east, west], active=True, installed_kwp=30.0, module_efficiency=0.1
    )
    np.testing.assert_allclose(measured["ac_kw"], 3 * assumed["ac_kw"])
    np.testing.assert_array_equal(measured["ac_kw"], measured_other_efficiency["ac_kw"])
    assert measured.attrs["capacity_source"] == "measured"
    assert measured.attrs["coverage_fraction"] == pytest.approx(1.5)
    assert measured_other_efficiency.attrs["coverage_fraction"] == pytest.approx(3.0)

    east_capacity = simulate_building(weather, [east], active=True, installed_kwp=7.5)
    west_capacity = simulate_building(weather, [west], active=True, installed_kwp=22.5)
    np.testing.assert_allclose(measured["ac_kw"], east_capacity["ac_kw"] + west_capacity["ac_kw"])


def test_monthly_irradiation_targets_apply_per_plane_before_activation(weather):
    east_targets = np.arange(40.0, 52.0)
    west_targets = np.arange(20.0, 32.0)
    east = RoofPlane(20.0, 30.0, -90.0, 3, east_targets)
    west = RoofPlane(80.0, 45.0, 90.0, 5, west_targets)
    params = {"active": True, "coverage_fraction": 0.5, "calibrate_monthly": True}
    full = simulate_building(weather, [east, west], **params)
    expected_kwh = (20.0 * east_targets + 80.0 * west_targets) * 0.5 * 0.20 * 0.80
    np.testing.assert_allclose(full["ac_kwh"].groupby(full.index.month).sum(), expected_kwh)

    activation = datetime(2025, 4, 15, 12, 30)
    commissioned = simulate_building(weather, [east, west], activated_at=activation, **params)
    commissioned_mask = full.index >= pd.Timestamp(activation).tz_localize(full.index.tz)
    assert commissioned.loc[~commissioned_mask, "ac_kw"].eq(0.0).all()
    np.testing.assert_array_equal(
        commissioned.loc[commissioned_mask, "ac_kw"], full.loc[commissioned_mask, "ac_kw"]
    )


def test_active_requires_geometry_sizing_and_complete_calibration_inputs(weather):
    roof = RoofPlane(20.0, 30.0, 0.0, 3)
    inactive = simulate_building(weather, [], active=False)
    assert inactive["ac_kw"].eq(0.0).all()
    with pytest.raises(ValueError, match="eligible roof"):
        simulate_building(weather, [], active=True, installed_kwp=5.0)
    with pytest.raises(ValueError, match="positive areas"):
        simulate_building(weather, [replace(roof, area_m2=np.nan)], active=True, installed_kwp=5.0)
    with pytest.raises(ValueError, match="coverage fraction"):
        simulate_building(weather, [roof], active=True)

    for targets in (None, [1.0] * 11, [1.0] * 11 + [np.nan], [1.0] * 11 + [-1.0]):
        with pytest.raises(ValueError, match="12 finite, nonnegative"):
            simulate_building(
                weather, [replace(roof, monthly_radiation=targets)],
                active=True, installed_kwp=5.0, calibrate_monthly=True,
            )

    zero_weather = replace(
        weather, ghi=np.zeros_like(weather.ghi), dni=np.zeros_like(weather.dni),
        dhi=np.zeros_like(weather.dhi),
    )
    with pytest.raises(ValueError, match="positive roof irradiation target and zero modeled"):
        simulate_building(
            zero_weather, [replace(roof, monthly_radiation=[1.0] * 12)],
            active=True, installed_kwp=5.0, calibrate_monthly=True,
        )


def test_leap_target_year_uses_real_leap_cells_or_entire_fallback_day(tmp_path):
    normal_epw = _write_epw(tmp_path / "normal.epw")
    leap_epw = _write_epw(tmp_path / "leap.epw", year=2024)
    partial = _write_epw(tmp_path / "partial.epw", year=2024, partial_leap_day=True)
    fallback = prepare_weather(normal_epw, 2024)
    real = prepare_weather(leap_epw, 2024)
    pd.testing.assert_index_equal(fallback.timestamps, real.timestamps)
    assert len(fallback.timestamps) == 8784
    noon = fallback.timestamps[fallback.daylight] == pd.Timestamp("2024-02-29T12:00:00+01:00")
    np.testing.assert_array_equal(fallback.ghi[noon], [560.0])
    np.testing.assert_array_equal(real.ghi[noon], [620.0])
    np.testing.assert_array_equal(real.apparent_zenith, fallback.apparent_zenith)
    with pytest.raises(ValueError, match="2024-02-29T23:00:00"):
        prepare_weather(partial, 2024)
