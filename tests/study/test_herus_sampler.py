from __future__ import annotations

import csv
import json
import math
from collections import Counter
from pathlib import Path
from statistics import mean, stdev

import pytest

from urban_energy.study.herus_sampler import (
    STRATUM_FIELDS, assign_proxy_thermal_parameters, coupled_sample, effective_h_spec, era_per_dwelling_medians,
    load_herus_population, main, stratified_sample, transfer_sample, validate_sample, validate_transferred_sample,
)
from urban_energy.study.location_tiers import LOCATION_BY_COMMUNE


@pytest.fixture
def population():
    rows = []
    for i in range(1200):
        dwellings = 1 + i % 13
        rows.append({
            "egid": str(i), "is_new_build": i % 5 == 0,
            "dwelling_class": "SFH" if dwellings == 1 else "MFH_small" if dwellings <= 6 else "MFH_large",
            "heatingSystem": "HeatPump" if i % 3 == 0 else "DistrictHeating" if i % 5 == 1 else "Other",
            "pvAdopted": i % 7 < 3, "dwelling_count": dwellings,
            "matched_household_count": dwellings - (i % 17 == 0),
            "construction_year": 1950 + i % 100, "grid_x": i // 10, "grid_y": i % 3,
        })
    return rows


@pytest.mark.parametrize("size", [240, 480])
def test_stratum_floor_weights_and_heat_pump_oversampling(population, size):
    sample = stratified_sample(population, size, seed=-42, min_per_stratum=2)
    proportional = stratified_sample(population, size, seed=-42, hp_oversampling=1)
    assert sample == stratified_sample(population[::-1], size, seed=-42, min_per_stratum=2)
    assert len(sample) == len({r["egid"] for r in sample}) == size
    assert math.fsum(r["w_h"] for r in sample) == len(population)
    sizes = Counter(tuple(r[k] for k in STRATUM_FIELDS) for r in population)
    counts = Counter(tuple(r[k] for k in STRATUM_FIELDS) for r in sample)
    assert counts.keys() == sizes.keys()
    for row in sample:
        key = tuple(row[k] for k in STRATUM_FIELDS)
        assert row["N_h"] == sizes[key]
        assert row["n_h"] == counts[key] >= min(sizes[key], 2)
        assert row["pi_h"] == counts[key] / sizes[key]
        assert row["w_h"] == sizes[key] / counts[key]
    assert sum(r["heatingSystem"] == "HeatPump" for r in sample) > sum(
        r["heatingSystem"] == "HeatPump" for r in proportional
    )
    report = validate_sample(population, sample)
    for key in ("buildings", "HeatPump", "DistrictHeating", "Other", "new_buildings", "pv_buildings"):
        assert report["totals"][key]["error"] == pytest.approx(0.0, abs=1e-12)


def test_ht_estimates_a_non_stratifying_total_across_100_seeds(population):
    true_total = sum(r["dwelling_count"] for r in population)
    totals = [
        math.fsum(r["w_h"] * r["dwelling_count"] for r in stratified_sample(population, 240, seed=seed))
        for seed in range(100)
    ]
    assert stdev(totals) > 0
    assert abs(mean(totals) - true_total) < 3 * stdev(totals) / math.sqrt(len(totals))


def test_proxy_thermal_parameters_are_complete_and_repeatable(population):
    parameters = [assign_proxy_thermal_parameters(row) for row in stratified_sample(population, 480)]
    numeric_fields = ("area_m2", "c_J_K", "ua_W_K", "c_air_J_K", "c_mass_J_K",
                      "h_out_W_K", "h_out_mass_W_K", "h_mass_W_K",
                      "gains_conv_fraction", "solar_conv_fraction", "heat_conv_fraction",
                      "cooling_capacity_W", "cooling_cop")
    for row in parameters:
        assert all(math.isfinite(row[k]) for k in numeric_fields)
        assert row["c_air_J_K"] + row["c_mass_J_K"] == row["c_J_K"]
        assert row["h_out_W_K"] + row["h_out_mass_W_K"] == row["ua_W_K"]
        assert row["cooling_enabled"] == (row["heatingSystem"] == "HeatPump")
        assert (row["cooling_capacity_W"] > 0) == row["cooling_enabled"]
        assert assign_proxy_thermal_parameters(row) == row


@pytest.mark.parametrize(("raw", "state", "expected"), [
    (2.05, "NotRenovated", 2.05), (2.05, "LR", 1.806), (2.05, "HR", 1.257),
    (0.83, "LR", 0.83), (0.83, "HR", 0.83), (0.70, "HR", 0.83),
    (0.70, "NotRenovated", 0.70),
])
def test_effective_h_spec(raw, state, expected):
    assert effective_h_spec(raw, state) == pytest.approx(expected)


def test_era_repair_uses_geometry_then_normal_inventory_medians(population):
    building = dict(population[1], dwelling_count=2, heatingSystem="HeatPump", period="1961-1970",
                    area_era_m2_observed=30.0, num_floors=2, area_footprint_m2=60.0,
                    renovationState="HR", **{"class": "MFH"})
    normal = [dict(building, period=period, area_era_m2_observed=area) for period, area in (
        ("1961-1970", 100.0), ("1961-1970", 200.0), ("1961-1970", 42.0), ("1981-1985", 300.0),
    )]
    medians = era_per_dwelling_medians([building, *normal])
    assert medians == {("MFH",): 100.0, ("MFH", "1961-1970"): 75.0, ("MFH", "1981-1985"): 150.0}
    args = {"era_per_dw_medians": medians}
    geom = assign_proxy_thermal_parameters(building, **args)
    matched = assign_proxy_thermal_parameters(dict(building, num_floors=0), **args)
    fallback = assign_proxy_thermal_parameters(dict(building, num_floors=0, period="unknown"), **args)
    proxy = assign_proxy_thermal_parameters(dict(building, num_floors=0))
    for repaired, expected_area, source in (
        (geom, 102.0, "geom"), (matched, 150.0, "dwellings"),
        (fallback, 200.0, "dwellings"), (proxy, 200.0, "dwellings"),
    ):
        assert repaired["area_source"] == f"building_inventory_era_repaired_{source}"
        assert repaired["area_m2"] == pytest.approx(expected_area)
        assert repaired["area_era_m2_raw"] == 30.0
        assert repaired["dwelling_count"] == 2
        assert repaired["cooling_capacity_W"] == pytest.approx(30.0 * expected_area)
        raw_h = repaired["ua_W_K_unrenovated"] / repaired["area_m2"]
        assert repaired["h_spec_W_m2K"] == effective_h_spec(raw_h, "HR")
        assert repaired["h_out_W_K"] + repaired["h_out_mass_W_K"] == repaired["ua_W_K"]


def test_regional_era_anomaly_preserves_all_28_dwellings():
    root = Path(__file__).resolve().parents[2] / "HERUS_ABM_data"
    population = load_herus_population(root)
    row = next(row for row in population if row["egid"] == "SYNB_2041_WE_0004144")
    repaired = assign_proxy_thermal_parameters(row, era_per_dw_medians=era_per_dwelling_medians(population))
    assert repaired["dwelling_count"] == 28
    assert repaired["area_era_m2_raw"] == pytest.approx(282.89342589256665)
    assert repaired["area_m2"] == 3080.0
    assert repaired["area_source"] == "building_inventory_era_repaired_dwellings"


def test_cli_joins_one_snapshot_and_accepts_inventory_or_snapshot_override(tmp_path):
    root = tmp_path / "herus"
    source = root / "Urban Twin HERUS ABM output" / "growth_2pct" / "buildings_2050_TE.csv"
    source.parent.mkdir(parents=True)
    source.write_text(
        "seed,egid,x,y,heatingSystem,pvAdopted\n"
        "20000,42,0,0,Oil,False\n"
        "20001,42,249.5,-0.1,HeatPump,True\n"
        "20001,SYNB_a,250,500,DistrictHeating,False\n",
        encoding="utf-8",
    )
    hh = root / "UrbanTwin HERUS ABM input" / "synthetic_households_matched_growth2pct.csv"
    hh.parent.mkdir()
    hh.write_text(
        "BuildingEGID,DwellingID,BuildingConstructionYear,BuildingIsSynthetic\n"
        "42,A,1967,False\n42,A,1967,False\n42,B,1967,False\n"
        "SYNB_a,C,2036,True\n",
        encoding="utf-8",
    )
    base = load_herus_population(root, growth="2pct", scenario="TE", herus_seed=20001)
    assert base[0]["dwelling_count"] == 2
    assert base[0]["matched_household_count"] == 3
    assert base[1]["is_new_build"]
    inventory = tmp_path / "synthetic_buildings_final_growth2pct.csv"
    inventory.write_text("egid,dwelling_count,area_era_m2,area_roof_solar_m2\n42,7,650.0,110.5\n", encoding="utf-8")
    out, report = tmp_path / "sample.csv", tmp_path / "sample.json"
    main(["--herus-root", str(root), "--growth", "2pct", "--scenario", "TE", "--n", "2",
          "--herus-seed", "20001", "--seed", "123", "--buildings-table", str(inventory),
          "--output-csv", str(out), "--validation-json", str(report)])
    with out.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["dwelling_class"] == "MFH_medium"
    assert rows[0]["raw_heating_system"] == "HeatPump"
    assert float(rows[0]["area_m2"]) == pytest.approx(650.0)
    assert float(rows[0]["area_roof_solar_m2"]) == pytest.approx(110.5)
    assert rows[0]["grid_x"] == "0" and rows[0]["grid_y"] == "-1"
    assert rows[0]["heatingSystem"] == "HeatPump"
    assert rows[1]["grid_x"] == "1" and rows[1]["grid_y"] == "2"
    assert json.loads(report.read_text())["totals"]["buildings"] == {
        "population": 2, "weighted": 2.0, "error": 0.0,
    }
    override = tmp_path / "adoption_snapshot.csv"
    override.write_text("egid,x,y,heatingSystem,pvAdopted\n42,0,0,Oil,False\n", encoding="utf-8")
    full = load_herus_population(root, households_table=hh, buildings_table=override)
    assert len(full) == 1
    assert full[0]["heatingSystem"] == "Other"


@pytest.fixture
def coupled_frames():
    existing = [
        dict(egid=str(i), is_new_build=False, dwelling_count=1, dwelling_class="SFH",
             heatingSystem="Other", raw_heating_system="Oil", pvAdopted=True, renovationState="NotRenovated",
             construction_year=1980, grid_x=1, grid_y=1, id_city="5581", matched_household_count=1,
             **{"class": "SFH"})
        for i in range(3)
    ]
    frozen = stratified_sample(existing, 2, seed=1)
    target = [
        dict(row, heatingSystem="HeatPump", raw_heating_system="HeatPump", pvAdopted=False,
             renovationState="HR") if row["egid"] == frozen[0]["egid"] else dict(row)
        for row in existing
    ]
    for commune in ("5581", "5582", "5514"):
        for kind in ("SFH", "MFH"):
            for i in range(6):
                target.append(dict(existing[0], egid=f"SYNB_{commune}_{kind}_{i}", id_city=commune,
                                   is_new_build=True, construction_year=2040, **{"class": kind}))
    return target, existing, frozen


def test_coupled_sample_keeps_reference_design_and_uses_target_building(coupled_frames):
    target, reference, frozen = coupled_frames
    sample = coupled_sample(target, reference, frozen, new_build_n=32, seed=87)
    assert sample == coupled_sample(target[::-1], reference[::-1], frozen[::-1], new_build_n=32, seed=87)
    existing = [row for row in sample if row["sampling_component"] == "coupled_existing"]
    assert [row["egid"] for row in existing] == [row["egid"] for row in frozen]
    assert {row["design_stratum"] for row in existing} == {"False|SFH|Other|True"}
    for before, after in zip(frozen, existing, strict=True):
        assert all(before[key] == after[key] for key in ("pi_h", "w_h", "N_h", "n_h"))
    row = existing[0]
    assert row["heatingSystem"] == row["raw_heating_system"] == "HeatPump"
    assert not row["pvAdopted"] and row["renovationState"] == "HR"
    assert row["cooling_enabled"]
    assert row["ua_W_K"] < row["ua_W_K_unrenovated"]
    cells = Counter((LOCATION_BY_COMMUNE[row["id_city"]], row["class"]) for row in sample if row["is_new_build"])
    assert len(cells) == 6
    assert cells["Intermediate", "MFH"] == cells["Intermediate", "SFH"] == 6
    assert sorted(cells.values()) == [5, 5, 5, 5, 6, 6]
    assert math.fsum(row["w_h"] for row in existing) == len(reference)
    assert math.fsum(row["w_h"] for row in sample) == len(target)
    report = validate_sample(target, sample)
    assert report["sampling_components"] == {"coupled_existing": 2, "new_build_stratified": 32}
    assert all(group["weighted_buildings"] == group["N_h"] for group in report["design_strata"])
    assert {row["design_stratum"] for row in sample if row["is_new_build"]} == {
        f"{tier}|{kind}|True|SFH|Other|True" for tier, kind in cells
    }


@pytest.mark.parametrize("fault,expected", [
    ("duplicate_target", "target population EGIDs must be nonempty and unique"),
    ("duplicate_frozen", "frozen sample EGIDs must be nonempty and unique"),
    ("missing_target", "existing EGID sets differ"),
    ("frozen_weight", "invalid inclusion probabilities or weights"),
    ("frozen_stratum", "frozen sample stratum disagrees"),
])
def test_coupled_sample_rejects_inconsistent_frames_and_designs(coupled_frames, fault, expected):
    target, reference, frozen = coupled_frames
    if fault == "duplicate_target":
        target.append(target[0])
    elif fault == "duplicate_frozen":
        frozen.append(frozen[0])
    elif fault == "missing_target":
        target.pop(0)
    elif fault == "frozen_weight":
        frozen[0]["w_h"] = 2
    else:
        frozen[0]["pvAdopted"] = False
    with pytest.raises(ValueError, match=expected):
        coupled_sample(target, reference, frozen, new_build_n=32)


@pytest.mark.parametrize("output_flag", ["--output", "--output-csv", "--validation-json"])
def test_coupled_cli_refuses_to_overwrite_frozen_sample(tmp_path, capsys, output_flag):
    frozen = tmp_path / "frozen.csv"
    frozen.write_bytes(b"frozen sample")
    linked = tmp_path / "alias.csv"
    linked.symlink_to(frozen)
    with pytest.raises(SystemExit) as exc:
        main(["--couple-existing-from", str(frozen), output_flag, str(linked)])
    assert exc.value.code == 2
    assert "output must not overwrite --couple-existing-from" in capsys.readouterr().err
    assert frozen.read_bytes() == b"frozen sample"


def test_transfer_preserves_frozen_design_and_regenerates_physics(coupled_frames):
    target, reference, frozen = coupled_frames
    target = target[:len(reference)]
    before = [dict(r) for r in frozen]
    original = assign_proxy_thermal_parameters(frozen[0])
    sample = transfer_sample(target, reference, frozen)
    assert frozen == before
    assert len(sample) == 2
    for row, source in zip(sample, frozen, strict=True):
        assert row["sampling_component"] == "transferred_design"
        assert row["design_origin"] == "stratified"
        for field in ("egid", "N_h", "n_h", "pi_h", "w_h"):
            assert row[field] == source[field]
    assert sample[0]["ua_W_K"] < original["ua_W_K"]
    assert sample[0]["cooling_capacity_W"] > original["cooling_capacity_W"] == 0
    assert sample[0]["heatingSystem"] == sample[0]["raw_heating_system"] == "HeatPump"
    assert sample[0]["pvAdopted"] is False and sample[0]["renovationState"] == "HR"
    report = validate_transferred_sample(target, reference, sample)
    assert report["totals"]["buildings"]["weighted"] == 3
    assert report["totals"]["renovated_buildings"]["error"] == 0.5
    assert report["totals"]["HeatPump"]["population"] == 1
    assert report["totals"]["pv_buildings"]["weighted"] == 1.5


def test_transfer_coupled_draw_checks_reference_not_target_strata(coupled_frames):
    reference, first, original = coupled_frames
    frozen = coupled_sample(reference, first, original, new_build_n=32, seed=87)
    target = [dict(r, pvAdopted=not r["pvAdopted"]) for r in reference]
    sample = transfer_sample(target, reference, frozen)
    assert len(sample) == len(frozen)
    for row, source in zip(sample, frozen, strict=True):
        assert row["design_origin"] == source["sampling_component"]
        assert row["design_stratum"] == source["design_stratum"]
        assert row["w_h"] == source["w_h"]
    for field, bad in (("N_h", 4), ("n_h", 0), ("pi_h", 0.25), ("w_h", 1.5000000000000002),
                       ("design_origin", "invalid"), ("sampling_component", "coupled_existing"),
                       ("design_stratum", "invalid"), ("renovationState", "unrelated")):
        with pytest.raises(ValueError):
            validate_transferred_sample(target, reference, [dict(sample[0], **{field: bad}), *sample[1:]])


def test_transfer_egid_and_frozen_weight_guards(population):
    frozen = stratified_sample(population)
    for target, reference, draw in (
        (population[1:], population, frozen), (population, population + population[:1], frozen),
        (population + population[:1], population, frozen), (population, population, frozen + frozen[:1]),
        (population, population, [dict(frozen[0], w_h=0), *frozen[1:]]),
    ):
        with pytest.raises(ValueError):
            transfer_sample(target, reference, draw)
