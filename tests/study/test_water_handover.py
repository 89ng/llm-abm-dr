"""Unit checks and whole-package validation for the Lausanne water handover."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as arrow_csv
import pyarrow.parquet as pq
import pytest

from urban_energy.study import regional_480 as regional
from urban_energy.study import water_handover as water
from urban_energy.study.regional_scenarios import SCENARIO_SPECS

TOTALS = {"1pct": (1464, 32146, 151293, 317112), "2pct": (1466, 40705, 195464, 406305)}
METRICS = (
    "mean_at_home_share", "mean_awake_home_share", "daytime_09_17_home_share",
    "effective_occupied_households", "effective_awake_households",
    "effective_occupied_persons", "effective_awake_persons",
)


def test_sorted_household_match_and_exact_person_weights(tmp_path, monkeypatch):
    monkeypatch.setitem(water.EXPECTED, "1pct", (1, 2, 3, 8))
    (tmp_path / "synthetic_buildings_final_growth1pct.csv").write_text(
        "egid,class,x,y,n_dwellings\nb,,250,499,1\na,SFH,251,250,2\n")
    matched = tmp_path / "synthetic_households_matched_growth1pct.csv"
    matched.write_text("BuildingEGID,DwellingID,hhsize_num,is_matched_to_dwelling\n"
                       "a,a_D0002,1,True\nb,b_D0001,3,True\na,a_D0001,4,True\n")
    census = water.load_census("1pct", tmp_path)
    assert census.cells.tolist() == [[1, 1]]
    assert [r["dwelling_class"] for r in census.buildings] == ["SFH", "MFH"]
    assert census.sizes.tolist() == [4, 1, 3]
    assignments = SimpleNamespace(building=np.array([0, 0, 1]), profiles=np.array([0, 1, 1]))
    daily = np.array([[[1, .25], [.5, 0]], [[.5, .25], [.25, 0]], [[0, .5], [1, 0]]])
    result = water.aggregate(census, assignments, daily)
    expected = [[2/3, 1/12], [1/3, 1/12], [2/3, 1/6], [2, .25], [1, .25], [6, 1], [3, 1]]
    for key, values in zip(METRICS, expected, strict=True):
        np.testing.assert_allclose(result[key], [values], rtol=0, atol=1e-15)

    # Preserve the global totals but assign one dwelling to the wrong building.
    matched.write_text(matched.read_text().replace("a,a_D0002", "b,a_D0002"))
    with pytest.raises(ValueError, match="per-building"):
        water.load_census("1pct", tmp_path)


def test_continuous_weekday_replay_and_weekend_correction():
    pools = {}
    for season, month in (("winter", 1), ("spring", 4)):
        start = datetime.fromisoformat(f"2025-{month:02}-01T00:00:00+01:00")
        day, slot = np.divmod(np.arange(24 * 96), 96)
        home = (slot < day + month) | (slot >= 68)
        pools[season] = SimpleNamespace(start=start, keys=((0, "test"),),
                                        occupancy=home[None, :], sleeping=(slot < 2)[None, :])
    actual = water.profile_days(pools, None)
    assert water.START.isoformat() == "2050-01-01T00:00:00+01:00"
    for i in range(365):
        midnight = water.START + timedelta(days=i)
        pool = pools["spring" if 4 <= midnight.month <= 10 else "winter"]
        source = (midnight.date() - pool.start.date()).days % 21
        home = pool.occupancy[0].reshape(-1, 96)[source].copy()
        asleep = pool.sleeping[0, :96]
        stamps = [midnight + timedelta(minutes=15 * j) for j in range(96)]
        corrected = regional.apply_weekend_daytime_presence(stamps, home, asleep, "r000:test", 42)
        home = corrected.occupancy_bool
        assert tuple(field[0, i] for field in actual) == (
            home.mean(), (home & ~asleep).mean(), home[36:68].mean())


@pytest.fixture(scope="module")
def summary():
    return json.loads((water.OUTPUT / "summary_stats.json").read_text())


@pytest.fixture(scope="module")
def static():
    rows = regional.csv_rows(water.OUTPUT / "grid_static.csv")
    assert tuple(rows[0]) == (
        "growth_case", "grid_x", "grid_y", "x_lv95", "y_lv95", "lat", "lon",
        "n_buildings", "n_sfh_buildings", "n_mfh_buildings", "n_dwellings",
        "n_households", "n_persons", "mean_household_size",
    )
    keys = [(r["growth_case"], int(r["grid_x"]), int(r["grid_y"])) for r in rows]
    assert keys == sorted(set(keys))
    assert len(rows) == 2930
    return {g: [r for r in rows if r["growth_case"] == g] for g in TOTALS}


def test_scenario_lookup_and_files(summary):
    rows = regional.csv_rows(water.OUTPUT / "scenario_lookup.csv")
    assert tuple(rows[0]) == ("scenario_id", "public_label", "growth_case", "climate_case",
                              "technology_case", "occupancy_case", "daily_csv_file", "notes")
    assert len(rows) == summary["scenario_rows"] == 8
    assert len({r["public_label"] for r in rows}) == 8
    assert {r["scenario_id"] for r in rows} == set(SCENARIO_SPECS)
    for r in rows:
        g, tech, mode = r["scenario_id"].split("_")
        assert (g, tech, mode) == (r["growth_case"], r["technology_case"], r["occupancy_case"])
        assert r["daily_csv_file"] == f"csv/grid_daily_occupancy_{g}_{mode}.csv.gz"
        assert r["climate_case"] in r["public_label"]
        assert ("Economic-Only" if tech == "te" else "Behavioral + Social") in r["public_label"]
        assert ("Routine" if mode == "routine" else "Expanded WFH") in r["public_label"]
    assert len(summary["file_sizes_bytes"]) == 8
    for name, size in summary["file_sizes_bytes"].items():
        assert (water.OUTPUT / name).stat().st_size == size > 0


@pytest.mark.parametrize("growth", TOTALS)
def test_census_and_regional_grids(growth, static, summary):
    rows = static[growth]
    totals = tuple(sum(int(r[k]) for r in rows) for k in ("n_buildings", "n_households", "n_persons"))
    assert (len(rows), *totals) == TOTALS[growth]
    assert summary["stock"][growth]["unmatched_households"] == 0
    for row in rows:
        assert int(row["n_sfh_buildings"]) + int(row["n_mfh_buildings"]) == int(row["n_buildings"])
        assert int(row["n_dwellings"]) == int(row["n_households"]) >= 1
        assert float(row["mean_household_size"]) == round(int(row["n_persons"]) / int(row["n_households"]), 4)
    for spec in SCENARIO_SPECS.values():
        if spec.growth != growth:
            continue
        ref = regional.csv_rows(regional.OUTPUT / spec.directory / "spatial_grids.csv")
        for row, source in zip(rows, ref, strict=True):
            gx, gy = int(row["grid_x"]), int(row["grid_y"])
            assert (gx, gy) == (int(source["grid_x"]), int(source["grid_y"]))
            assert int(row["x_lv95"]) == int(source["x"]) == 250 * gx + 125
            assert int(row["y_lv95"]) == int(source["y"]) == 250 * gy + 125
            assert (float(row["lat"]), float(row["lon"])) == (float(source["lat"]), float(source["lon"]))
            extra = int((gx, gy) == (10128, 4604))  # Census-only EGID 280070095
            assert int(row["n_buildings"]) == int(source["n_buildings"]) + extra
            assert int(row["n_dwellings"]) == int(source["n_dwellings"]) + 2 * extra


@pytest.mark.parametrize("growth", TOTALS)
def test_all_daily_rows_and_csv_parity(growth, static, summary):
    pq_file = pq.ParquetFile(water.OUTPUT / "grid_daily_occupancy.parquet")
    assert pq_file.metadata.num_rows == summary["daily_rows"] == 2_138_900
    assert summary["parquet_csv_max_abs_diff"] == 0
    assert pq_file.schema_arrow.names == [
        "growth_case", "occupancy_case", "day_of_year", "date", "weekday", "is_weekend",
        "grid_x", "grid_y", *METRICS,
    ]
    assert pq_file.schema_arrow.types == [
        pa.string(), pa.string(), pa.int16(), pa.date32(), pa.uint8(), pa.bool_(),
        pa.int16(), pa.int16(), *([pa.float32()] * 7),
    ]
    n = len(static[growth])
    households = np.array([int(r["n_households"]) for r in static[growth]])
    persons = np.array([int(r["n_persons"]) for r in static[growth]])
    weekdays = (np.arange(365) + 5) % 7
    dates = np.arange("2050-01-01", "2051-01-01", dtype="datetime64[D]")
    worlds = {}
    for mode in ("routine", "wfh"):
        meta = summary["worlds"][f"{growth}_{mode}"]
        group = 2 * int(growth == "2pct") + int(mode == "wfh")
        assert all(pq_file.metadata.row_group(group).column(i).compression == "ZSTD" for i in range(15))
        table = pq_file.read_row_group(group)
        csv = arrow_csv.read_csv(water.OUTPUT / meta["daily_csv_file"],
                                 convert_options=arrow_csv.ConvertOptions(column_types=pq_file.schema_arrow))
        assert table.num_rows == meta["rows"] == 365 * n
        assert table.equals(csv)
        assert pc.unique(table["growth_case"]).to_pylist() == [growth]
        assert pc.unique(table["occupancy_case"]).to_pylist() == [mode]
        for field, expected in (("date", dates), ("day_of_year", np.arange(1, 366)),
                                ("weekday", weekdays), ("is_weekend", weekdays >= 5)):
            np.testing.assert_array_equal(table[field].to_numpy(), np.repeat(expected, n))
        for field in ("grid_x", "grid_y"):
            np.testing.assert_array_equal(table[field].to_numpy(), np.tile([int(r[field]) for r in static[growth]], 365))
        data = {k: table[k].to_numpy().reshape(365, n) for k in METRICS}
        worlds[mode] = data
        home, awake, daytime, hh, awake_hh, people, awake_people = data.values()
        assert np.all((0 <= awake) & (awake <= home) & (home <= 1))
        assert np.all((0 <= daytime) & (daytime <= 1))
        assert np.all((0 <= awake_hh) & (awake_hh <= hh) & (hh <= households))
        assert np.all((0 <= awake_people) & (awake_people <= people) & (people <= persons))
        for share, count in ((home, hh), (awake, awake_hh)):
            assert np.all(abs(share * households - count) <= 0.000051 * households + 0.00051)
        for key, values in data.items():
            daily = np.average(values, axis=1, weights=households) if key in METRICS[:3] else values.sum(axis=1, dtype=float)
            tolerance = 0.000051 if key in METRICS[:3] else n * 0.0007
            assert meta["means"]["annual"][key] == pytest.approx(daily.mean(), abs=tolerance)
    wfh = summary["worlds"][f"{growth}_wfh"]
    assert abs(wfh["achieved_cluster0_share"] - 0.65) <= 0.5 / households.sum()
    for key in METRICS:
        delta = worlds["wfh"][key] - worlds["routine"][key]
        assert np.all(delta[weekdays >= 5] == 0)
        weights = households if key in METRICS[:3] else None
        assert np.all(np.average(delta[weekdays < 5], axis=1, weights=weights) > 0)
