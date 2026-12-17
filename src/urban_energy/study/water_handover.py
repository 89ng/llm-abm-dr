"""Generate the full-stock Lausanne 2050 daily water-model handover.

Run from the project root with python -m urban_energy.study.water_handover.
Person counts apply each matched dwelling's occupancy to all its members.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pyarrow as pa
import pyarrow.csv as arrow_csv
import pyarrow.parquet as pq

from . import regional_480 as regional
from .regional_scenarios import SCENARIO_SPECS, TWINS

INPUT = Path("HERUS_ABM_data/UrbanTwin HERUS ABM input")
OUTPUT = Path("outputs/water_handover_2050")
PARQUET = "grid_daily_occupancy.parquet"
# Cells, buildings, households, people
EXPECTED = {"1pct": (1464, 32146, 151293, 317112), "2pct": (1466, 40705, 195464, 406305)}
TARGETS = {"routine": None, "wfh": 0.65}
START = datetime(2050, 1, 1, tzinfo=timezone(timedelta(hours=1)))
DATES = tuple(START.date() + timedelta(days=i) for i in range(365))
WEEKDAYS = np.array([d.weekday() for d in DATES], dtype=np.uint8)
PERIODS = {
    "annual": np.ones(len(DATES), dtype=bool),
    "weekday": WEEKDAYS < 5,
    "weekend": WEEKDAYS >= 5,
    "winter": np.array([d.month in (12, 1, 2) for d in DATES]),
    "summer": np.array([d.month in (6, 7, 8) for d in DATES]),
}
SHARES = ("mean_at_home_share", "mean_awake_home_share", "daytime_09_17_home_share")
COUNTS = ("effective_occupied_households", "effective_awake_households",
          "effective_occupied_persons", "effective_awake_persons")
DAILY_SCHEMA = pa.schema([
    ("growth_case", pa.string()), ("occupancy_case", pa.string()),
    ("day_of_year", pa.int16()), ("date", pa.date32()), ("weekday", pa.uint8()),
    ("is_weekend", pa.bool_()), ("grid_x", pa.int16()), ("grid_y", pa.int16()),
    *((key, pa.float32()) for key in SHARES + COUNTS),
])


def daily_path(growth, mode):
    return f"csv/grid_daily_occupancy_{growth}_{mode}.csv.gz"


def scenario_lookup():
    rows = []
    for spec in SCENARIO_SPECS.values():
        climate = "Moderate Climate" if spec.growth == "1pct" else "High Warming (+2.5°C, ~RCP 6)"
        technology = "Economic-Only" if spec.technology == "te" else "Behavioral + Social"
        occupancy = "Routine" if spec.occupancy == "routine" else "Expanded WFH"
        rows.append(dict(
            scenario_id=spec.id,
            public_label=f"{spec.growth[0]}% Growth · {climate} · {technology} · {occupancy}",
            growth_case=spec.growth, climate_case=climate, technology_case=spec.technology,
            occupancy_case=spec.occupancy, daily_csv_file=daily_path(spec.growth, spec.occupancy),
            notes="Both technology cases share the same stock, households, population and occupancy.",
        ))
    return rows


@dataclass
class Census:
    buildings: list[dict]
    sizes: np.ndarray  # Building order, then ascending DwellingID within building
    cells: np.ndarray
    building_cell: np.ndarray
    households: np.ndarray
    persons: np.ndarray
    static: list[dict]


def read_input(path, types):
    data = arrow_csv.read_csv(path, convert_options=arrow_csv.ConvertOptions(
        include_columns=list(types), column_types=types))
    if any(col.null_count for col in data.columns):
        raise ValueError(f"Missing census values in {path}")
    return data


def load_census(growth, root=INPUT):
    inventory = read_input(root / f"synthetic_buildings_final_growth{growth}.csv", {
        "egid": pa.string(), "class": pa.string(), "x": pa.float64(), "y": pa.float64(),
        "n_dwellings": pa.int32(),
    }).sort_by("egid")
    matched = read_input(root / f"synthetic_households_matched_growth{growth}.csv", {
        "BuildingEGID": pa.string(), "DwellingID": pa.string(), "hhsize_num": pa.int32(),
        "is_matched_to_dwelling": pa.bool_(),
    }).sort_by([("BuildingEGID", "ascending"), ("DwellingID", "ascending")])
    ids = inventory["egid"].to_numpy()
    counts = inventory["n_dwellings"].to_numpy()
    sizes = matched["hhsize_num"].to_numpy()
    if len(set(ids)) != len(ids) or "" in ids or np.any(counts < 1):
        raise ValueError(f"{growth}: invalid building ID or dwelling count")
    if not matched["is_matched_to_dwelling"].to_numpy().all() or not np.array_equal(
            np.repeat(ids, counts), matched["BuildingEGID"].to_numpy()):
        raise ValueError(f"{growth}: unmatched household or per-building dwelling count mismatch")
    dwellings = matched["DwellingID"].to_numpy()
    if len(set(dwellings)) != len(sizes) or "" in dwellings or np.any(sizes < 1):
        raise ValueError(f"{growth}: invalid dwelling ID or household size")

    buildings = []
    for row in inventory.to_pylist():
        buildings.append(dict(
            egid=row["egid"], dwelling_count=row["n_dwellings"], w_h=1.0,
            dwelling_class="SFH" if row["class"] == "SFH" else "MFH",
            grid_x=int(row["x"] // 250), grid_y=int(row["y"] // 250),
        ))
    cells, index = np.unique([(b["grid_x"], b["grid_y"]) for b in buildings],
                             axis=0, return_inverse=True)
    building_counts = np.bincount(index)
    sfh = np.bincount(index[[b["dwelling_class"] == "SFH" for b in buildings]], minlength=len(cells))
    dwelling_cells = np.repeat(index, counts)
    households = np.bincount(dwelling_cells)
    persons = np.bincount(dwelling_cells, weights=sizes).astype(np.int64)
    totals = (len(cells), len(buildings), len(sizes), int(sizes.sum()))
    if totals != EXPECTED[growth]:
        raise ValueError(f"{growth}: unexpected census totals {totals}")
    static = []
    for i, (gx, gy) in enumerate(cells.tolist()):
        x, y = gx * 250 + 125, gy * 250 + 125
        lat, lon = regional.lv95_to_wgs84(x, y)
        static.append(dict(
            growth_case=growth, grid_x=gx, grid_y=gy, x_lv95=x, y_lv95=y,
            lat=f"{lat:.6f}", lon=f"{lon:.6f}", n_buildings=building_counts[i],
            n_sfh_buildings=sfh[i], n_mfh_buildings=building_counts[i] - sfh[i],
            n_dwellings=households[i], n_households=households[i], n_persons=persons[i],
            mean_household_size=f"{persons[i] / households[i]:.4f}",
        ))
    return Census(buildings, sizes, cells, index, households, persons, static)


def validate_grids(growth, census):
    """Check coordinates against every bundle, allowing only the known census addition."""
    static = {(r["grid_x"], r["grid_y"]): r for r in census.static}
    for spec in SCENARIO_SPECS.values():
        if spec.growth != growth:
            continue
        rows = regional.csv_rows(regional.OUTPUT / spec.directory / "spatial_grids.csv")
        reference = {(int(r["grid_x"]), int(r["grid_y"])): r for r in rows}
        if len(rows) != len(static) or reference.keys() != static.keys():
            raise ValueError(f"{spec.id}: grid keys differ")
        for key, row in static.items():
            ref = reference[key]
            for field, source in (("x_lv95", "x"), ("y_lv95", "y"), ("lat", "lat"), ("lon", "lon")):
                if float(row[field]) != float(ref[source]):
                    raise ValueError(f"{spec.id}: {field} mismatch in {key}")
            delta = tuple(row[k] - int(ref[k]) for k in ("n_buildings", "n_dwellings"))
            if delta != ((1, 2) if key == (10128, 4604) else (0, 0)):
                raise ValueError(f"{spec.id}: unexpected stock difference in {key}: {delta}")


def profile_days(pools, dwellings):
    # No study-week overrides. Replay.build handles the continuous 21-day
    # alignment and seeded weekend correction for all 320 profiles at once.
    starts = tuple(START + timedelta(seconds=i * regional.DT_S)
                   for i in range(len(DATES) * regional.STEPS_DAY))
    zeros = np.zeros(len(starts))
    calendar = regional.Weather(starts, zeros, zeros, zeros, weeks={})
    replay = regional.Replay.build(calendar, pools, dwellings, weekend_enabled=True)
    home = replay.occupied["winter"] | replay.occupied["spring"]
    sleeping = np.empty_like(home)
    for season, pool in pools.items():
        mask = replay.spring if season == "spring" else ~replay.spring
        sleeping[:, mask] = pool.sleeping[:, replay.profile_steps[mask]]
    shape = (len(home), len(DATES), regional.STEPS_DAY)
    awake = (home & ~sleeping).reshape(shape)
    home = home.reshape(shape)
    return home.mean(axis=2), awake.mean(axis=2), home[:, :, 36:68].mean(axis=2)


def aggregate(census, dwellings, daily):
    """Accumulate grid × profile weights, keeping household sizes paired with profile IDs."""
    home, awake, daytime = daily
    n_profiles = len(home)
    cells = census.building_cell[dwellings.building]
    bins = cells * n_profiles + dwellings.profiles
    shape = (len(census.cells), n_profiles)
    hh = np.bincount(bins, minlength=np.prod(shape)).reshape(shape).astype(float)
    persons = np.bincount(bins, weights=census.sizes, minlength=np.prod(shape)).reshape(shape)
    np.testing.assert_array_equal(hh.sum(axis=1), census.households)
    np.testing.assert_array_equal(persons.sum(axis=1), census.persons)

    # Restore integer interval totals before division to avoid BLAS-dependent
    # rounding at exact half-way decimals (e.g. 6/96 household-days).
    def effective(weights, shares):
        totals = weights @ shares
        exact = np.rint(totals * regional.STEPS_DAY) / regional.STEPS_DAY
        np.testing.assert_allclose(exact, totals, rtol=1e-13, atol=1e-14)
        return exact

    occupied_hh = effective(hh, home)
    awake_hh = effective(hh, awake)
    occupied_people = effective(persons, home)
    awake_people = effective(persons, awake)
    n = census.households[:, None]
    daytime_share = (hh @ daytime) / n
    for occupied, alert, limit in ((occupied_hh, awake_hh, n),
                                   (occupied_people, awake_people, census.persons[:, None])):
        if not np.all((0 <= alert) & (alert <= occupied) & (occupied <= limit)):
            raise ValueError("Invalid daily occupancy bounds")
    if not np.all((0 <= daytime_share) & (daytime_share <= 1)):
        raise ValueError("Invalid daytime occupancy bounds")
    return dict(zip(SHARES + COUNTS, (occupied_hh / n, awake_hh / n, daytime_share,
                                      occupied_hh, awake_hh, occupied_people, awake_people), strict=True))


def statistics(values, households):
    """Regional daily means from unrounded values and unweighted means across grid-days."""
    regional_means = {period: {} for period in PERIODS}
    grid_means = {period: {} for period in PERIODS}
    for key, data in values.items():
        daily = np.average(data, axis=0, weights=households) if key in SHARES else data.sum(axis=0)
        grid_daily = data.mean(axis=0)
        for period, mask in PERIODS.items():
            regional_means[period][key] = float(daily[mask].mean())
            grid_means[period][key] = float(grid_daily[mask].mean())
    return dict(means=regional_means, grid_day_means=grid_means)


def daily_table(growth, mode, cells, values):
    # Each row group contains a whole world, ordered by date, grid_x, grid_y.
    n = len(cells)
    size = n * len(DATES)
    columns = [
        pa.repeat(growth, size), pa.repeat(mode, size),
        np.repeat(np.arange(1, len(DATES) + 1), n),
        np.repeat(np.array(DATES, dtype="datetime64[D]"), n),
        np.repeat(WEEKDAYS, n), np.repeat(WEEKDAYS >= 5, n),
        np.tile(cells[:, 0], len(DATES)), np.tile(cells[:, 1], len(DATES)),
    ]
    for key in SHARES + COUNTS:
        data = values[key].T.ravel()
        columns.append(np.round(data, 4 if key in SHARES else 3).astype(np.float32))
    return pa.Table.from_arrays(columns, schema=DAILY_SCHEMA)


def write_records(path, records):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def verify_roundtrip(directory, worlds):
    parquet = pq.ParquetFile(directory / PARQUET)
    if parquet.schema_arrow != DAILY_SCHEMA or parquet.num_row_groups != len(worlds):
        raise ValueError("Invalid Parquet schema or row group count")
    options = arrow_csv.ConvertOptions(column_types=DAILY_SCHEMA)
    for i, world in enumerate(worlds.values()):
        table = parquet.read_row_group(i)
        csv_table = arrow_csv.read_csv(directory / world["daily_csv_file"], convert_options=options)
        if table.num_rows != world["rows"] or not table.equals(csv_table):
            raise ValueError(f"Parquet/CSV mismatch for {world['daily_csv_file']}")
    return {"rows": parquet.metadata.num_rows, "parquet_csv_max_abs_diff": 0.0}


def generate(directory):
    (directory / "csv").mkdir(parents=True, exist_ok=True)
    lookup = scenario_lookup()
    write_records(directory / "scenario_lookup.csv", lookup)
    survey, housing, *_ = regional.load_survey(regional.SURVEY, regional.RAW_SURVEY, regional.CROSSWALK)
    base = {s: regional.load_profiles(regional.APPLIANCE_ROOT, s) for s in ("winter", "spring")}
    clusters = base["winter"].gmm_clusters
    if len(clusters) != 160 or clusters != base["spring"].gmm_clusters:
        raise ValueError("Expected the same 160 seasonal donors")
    pools = {s: regional.append_wfh_twins(pool, regional.load_profiles(TWINS, s))
             for s, pool in base.items()}
    static, stocks, worlds = [], {}, {}
    daily = None
    with pq.ParquetWriter(directory / PARQUET, DAILY_SCHEMA, compression="zstd",
                          use_dictionary=["growth_case", "occupancy_case", "date", "grid_x", "grid_y",
                                          *SHARES, *COUNTS]) as writer:
        for growth in EXPECTED:
            census = load_census(growth)
            validate_grids(growth, census)
            static.extend(census.static)
            stocks[growth] = dict(
                n_grids=len(census.cells), n_buildings=len(census.buildings),
                n_dwellings=int(census.households.sum()), n_households=len(census.sizes),
                n_persons=int(census.sizes.sum()), unmatched_households=0,
                class_differs_from_single_dwelling_rule=sum(
                    (b["dwelling_class"] == "SFH") != (b["dwelling_count"] == 1) for b in census.buildings),
            )
            routine = regional.assign_dwellings(census.buildings, base, survey, housing)
            if daily is None:
                daily = profile_days(pools, routine)
            for mode, target in TARGETS.items():
                dwellings, meta = regional.assign_wfh_twins(census.buildings, routine, clusters, target)
                if target is not None and abs(meta["achieved_cluster0_share"] - target) * len(census.sizes) > 0.5:
                    raise ValueError(f"{growth}: WFH promotion missed its target")
                values = aggregate(census, dwellings, daily)
                table = daily_table(growth, mode, census.cells, values)
                writer.write_table(table)
                path = daily_path(growth, mode)
                with gzip.GzipFile(directory / path, "wb", compresslevel=5, mtime=0) as stream:
                    arrow_csv.write_csv(table, stream)
                worlds[f"{growth}_{mode}"] = dict(
                    rows=table.num_rows, daily_csv_file=path, **meta,
                    **statistics(values, census.households),
                )
                print(f"Wrote {path} ({table.num_rows:,} rows)", flush=True)
            for field in ("daytime_09_17_home_share", "mean_awake_home_share", "effective_awake_persons"):
                if (worlds[f"{growth}_wfh"]["means"]["weekday"][field]
                        <= worlds[f"{growth}_routine"]["means"]["weekday"][field]):
                    raise ValueError(f"{growth}: WFH did not increase weekday {field}")
    write_records(directory / "grid_static.csv", static)
    check = verify_roundtrip(directory, worlds)
    summary = dict(
        scenario_rows=len(lookup), static_rows=len(static), daily_rows=check["rows"],
        parquet_csv_max_abs_diff=check["parquet_csv_max_abs_diff"],
        calendar=dict(year=START.year, offset="+01:00", steps=len(DATES) * regional.STEPS_DAY, profiles=len(daily[0]),
                      days={k: int(mask.sum()) for k, mask in PERIODS.items()}),
        methodology=dict(
            means="Unrounded regional daily means. Shares are household-weighted, counts are regional sums.",
            grid_day_means="Unrounded averages giving each grid cell and day equal weight.",
            persons="All members follow the matched dwelling's profile.",
            seasons="Winter is Dec-Feb, summer is Jun-Aug. Replay uses winter Nov-Mar and spring Apr-Oct.",
            dwelling_class="Inventory SFH, otherwise MFH, including the blank class.",
            spatial_grids="All eight grids agree on keys and centers. Cell (10128, 4604) includes one "
                          "additional census building (EGID 280070095) with two matched dwellings in both cases.",
        ),
        stock=stocks, worlds=worlds,
        file_sizes_bytes={str(p.relative_to(directory)): p.stat().st_size
                          for p in sorted(directory.rglob("*")) if p.is_file()},
    )
    # Include the summary's own byte count once its digit width is stable.
    sizes = summary["file_sizes_bytes"]
    sizes["summary_stats.json"] = 0
    while True:
        payload = (json.dumps(summary, indent=2, allow_nan=False) + "\n").encode()
        if sizes["summary_stats.json"] == len(payload):
            break
        sizes["summary_stats.json"] = len(payload)
    (directory / "summary_stats.json").write_bytes(payload)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    out = parser.parse_args(argv).output_dir
    out.mkdir(parents=True, exist_ok=True)
    # Publish only after every world has passed the read-back checks.
    with TemporaryDirectory(dir=out) as staging:
        temp = Path(staging)
        summary = generate(temp)
        (out / "csv").mkdir(exist_ok=True)
        for name in summary["file_sizes_bytes"]:
            (temp / name).replace(out / name)
    print(f"Verified {summary['daily_rows']:,} daily rows in {out}")


if __name__ == "__main__":
    main()
