"""Stratified building samples for HERUS 2050 adoption snapshots."""
from __future__ import annotations

import argparse
import csv
import heapq
import json
import math
import random
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any, Sequence

from ..parameters.thermal.r2c2_iso import build_iso_2r2c_params
from .location_tiers import LOCATION_BY_COMMUNE
from .thermal_recipes import (
    QB_ERA_H_SIGNATURE_KW_M2_K,
    draw_mass_class,
    geak_priors,
    normalize_period,
    specific_capacity,
)

STRATUM_FIELDS = ("is_new_build", "dwelling_class", "heatingSystem", "pvAdopted")
DESIGN_FIELDS = ("N_h", "n_h", "pi_h", "w_h")
TRANSFERRED_DESIGN = "transferred_design"
COUPLED_EXISTING = "coupled_existing"
NEW_BUILD_STRATIFIED = "new_build_stratified"
_AREA_PER_DWELLING_M2 = {"SFH": 128.0, "MFH_small": 100.0, "MFH_medium": 88.0, "MFH_large": 80.0}
_ROOF_SOLAR_PER_DWELLING_M2 = {"SFH": 55.0, "MFH_small": 24.0, "MFH_medium": 14.0, "MFH_large": 9.0}
_QB_PERIOD_END = (1918, 1945, 1960, 1970, 1980, 1990, 2000, 2005, 2010, math.inf)
_EGID = ("egid", "EGID", "BuildingEGID")
_X = ("x", "X", "GKODE", "easting")
_Y = ("y", "Y", "GKODN", "northing")
_YEAR = ("construction_year", "constructionYear", "BuildingConstructionYear", "GBAUJ")
_NEW = ("is_new_build", "BuildingIsSynthetic", "is_synthetic", "isSynthetic")
_DWELLINGS = ("dwelling_count", "nDwellings", "n_dwellings", "number_of_dwellings", "GANZWHG")
_AREA_ERA = ("area_era_m2", "ERA", "GAREA")
_ROOF_SOLAR = ("area_roof_solar_m2", "roof_solar_m2")
_INSTALLED_PV_KW = ("installed_capacity_kW", "installed_pv_kw")
_SECTOR = ("sector", "Sector")
_CITY = ("id_city", "GGDENR")
_INVENTORY_FIELDS = ("num_floors", "area_footprint_m2", "period", "class",
                     "beginning_of_pv_installation", "REN_LE_AN", "REN_LD_AN", "energy_heating_kWh_y")
_BUILDING_COLUMNS = set(
    _X + _Y + _YEAR + _NEW + _DWELLINGS + _AREA_ERA + _ROOF_SOLAR
    + _INSTALLED_PV_KW + _SECTOR + _CITY + _INVENTORY_FIELDS
    + ("heatingSystem", "pvAdopted", "renovationState")
)


def _value(row, names):
    return next((row[name].strip() for name in names if row.get(name, "").strip()), "")


def _bool(value: str) -> bool:
    token = value.lower()
    if token in {"true", "1", "yes", "1.0"}:
        return True
    if token in {"false", "0", "no", "0.0"}:
        return False
    raise ValueError(f"invalid HERUS boolean {value!r}")


def _household_summary(path: Path) -> dict[str, dict]:
    summary: dict[str, dict] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            egid = row["BuildingEGID"].strip()
            if not egid or (row.get("is_matched_to_dwelling")
                            and not _bool(row["is_matched_to_dwelling"])):
                continue
            item = summary.setdefault(egid, {"households": 0, "dwellings": set(),
                                            "years": set(), "new": set()})
            item["households"] += 1
            if dwelling := row.get("DwellingID", "").strip():
                item["dwellings"].add(dwelling)
            if year := _value(row, _YEAR):
                item["years"].add(int(year))
            if new := _value(row, _NEW):
                item["new"].add(_bool(new))
    return summary


def _has_snapshot_fields(fields: list[str]) -> bool:
    return {"heatingSystem", "pvAdopted"}.issubset(fields) and all(
        set(aliases).intersection(fields) for aliases in (_EGID, _X, _Y)
    )


def _read_buildings(path: Path, herus_seed: int) -> dict[str, dict[str, str]]:
    buildings = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = csv.DictReader(handle)
        for row in rows:
            if row.get("seed", "").strip() and int(row["seed"]) != herus_seed:
                continue
            egid = _value(row, _EGID)
            if not egid or egid in buildings:
                raise ValueError(f"{path}: missing or duplicate EGID {egid!r} for seed {herus_seed}")
            buildings[egid] = {k: row[k] for k in _BUILDING_COLUMNS.intersection(row)}
    if not buildings:
        raise ValueError(f"{path}: no buildings for HERUS seed {herus_seed}")
    return buildings


def load_herus_population(
    herus_root: str | Path = "HERUS_ABM_data",
    *,
    growth: str = "1pct",
    scenario: str = "M1M2M3",
    herus_seed: int = 20000,
    buildings_table: str | Path | None = None,
    households_table: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Load one adoption snapshot and join matched households by EGID.

    A complete override supplies the snapshot directly. An inventory without
    adoption fields enriches the selected snapshot with building metadata.
    """
    if growth not in {"1pct", "2pct"} or scenario not in {"TE", "M1M2M3"}:
        raise ValueError("expected growth 1pct/2pct and scenario TE/M1M2M3")
    root = Path(herus_root)
    snapshot = root / "Urban Twin HERUS ABM output" / f"growth_{growth}" / f"buildings_2050_{scenario}.csv"
    matched = root / "UrbanTwin HERUS ABM input" / f"synthetic_households_matched_growth{growth}.csv"
    default_inventory = root / "UrbanTwin HERUS ABM input" / f"synthetic_buildings_final_growth{growth}.csv"
    inventory = {}
    if buildings_table is not None:
        override = Path(buildings_table)
        with override.open(newline="", encoding="utf-8-sig") as handle:
            fields = next(csv.reader(handle), [])
        if _has_snapshot_fields(fields):
            snapshot = override
        else:
            inventory = _read_buildings(override, herus_seed)
    elif default_inventory.is_file():
        inventory = _read_buildings(default_inventory, herus_seed)
    buildings = _read_buildings(snapshot, herus_seed)
    households = _household_summary(Path(households_table) if households_table else matched)

    population = []
    for egid, row in sorted(buildings.items()):
        metadata = inventory.get(egid, {})
        hh = households.get(egid, {})
        years = hh.get("years", ())
        new_flags = hh.get("new", ())
        if len(years) > 1 or len(new_flags) > 1:
            raise ValueError(f"conflicting household building metadata for EGID {egid}")
        year = _value(metadata, _YEAR) or _value(row, _YEAR)
        construction_year = int(year) if year else next(iter(years), None)
        new = _value(metadata, _NEW) or _value(row, _NEW)
        inferred_new = egid.startswith("SYNB_") or (
            construction_year is not None and construction_year >= 2025
        )
        is_new = _bool(new) if new else next(iter(new_flags), inferred_new)
        dwelling_count = _value(metadata, _DWELLINGS) or _value(row, _DWELLINGS)
        household_count = hh.get("households", 0)
        if dwelling_count:
            dwellings = int(dwelling_count)
            dwelling_source = "building_inventory"
        elif household_count:
            dwellings = len(hh["dwellings"]) or household_count
            dwelling_source = "matched_households"
        else:
            dwellings = 1
            dwelling_source = "unmatched_single_dwelling_proxy"
        if dwellings < 1:
            raise ValueError(f"nonpositive dwelling count for EGID {egid}")
        dwelling_class = (
            "SFH" if dwellings == 1 else
            "MFH_small" if dwellings <= 6 else
            "MFH_medium" if dwellings <= 15 else
            "MFH_large"
        )
        x = float(_value(metadata, _X) or _value(row, _X))
        y = float(_value(metadata, _Y) or _value(row, _Y))
        heating = row["heatingSystem"].strip()
        if not heating:
            raise ValueError(f"missing heatingSystem for EGID {egid}")
        area_era_raw = _value(metadata, _AREA_ERA) or _value(row, _AREA_ERA)
        roof_solar_raw = _value(metadata, _ROOF_SOLAR) or _value(row, _ROOF_SOLAR)
        installed_pv_raw = _value(metadata, _INSTALLED_PV_KW) or _value(row, _INSTALLED_PV_KW)
        sector = _value(metadata, _SECTOR) or _value(row, _SECTOR) or ""
        id_city = _value(metadata, _CITY) or _value(row, _CITY) or ""
        renovation_state = row.get("renovationState", "").strip() or "NotRenovated"
        inventory_fields = {key: _value(metadata, (key,)) or _value(row, (key,)) or None
                            for key in _INVENTORY_FIELDS}
        for key in ("num_floors", "area_footprint_m2", "energy_heating_kWh_y"):
            if inventory_fields[key] is not None:
                inventory_fields[key] = float(inventory_fields[key])
        population.append({
            "egid": egid,
            "x": x, "y": y,
            "grid_x": math.floor(x / 250), "grid_y": math.floor(y / 250),
            "sector": sector,
            "id_city": id_city,
            "is_new_build": is_new,
            "construction_year": construction_year,
            "matched_household_count": household_count,
            "dwelling_count": dwellings,
            "dwelling_count_source": dwelling_source,
            "dwelling_class": dwelling_class,
            "raw_heating_system": heating,
            "heatingSystem": heating if heating in {"HeatPump", "DistrictHeating"} else "Other",
            "pvAdopted": _bool(row["pvAdopted"]),
            "renovationState": renovation_state,
            "area_era_m2_observed": float(area_era_raw) if area_era_raw else None,
            "area_roof_solar_m2_observed": float(roof_solar_raw) if roof_solar_raw else None,
            "installed_capacity_kW_observed": float(installed_pv_raw) if installed_pv_raw else None,
            **inventory_fields,
        })
    return population


def _stratum(row: dict) -> tuple:
    return tuple(row[field] for field in STRATUM_FIELDS)


def stratified_sample(
    population: Sequence[dict],
    n: int = 480,
    *,
    seed: int = 0,
    hp_oversampling: float = 2.0,
    min_per_stratum: int = 1,
) -> list[dict[str, Any]]:
    """Draw SRS without replacement within each stratum and attach HT weights.

    Grid cells are retained for spatial diagnostics. They are finer than the
    sample budget allows for strata with positive inclusion probabilities.
    """
    return _draw_stratified(population, n, random.Random(seed), hp_oversampling, min_per_stratum)


def _draw_stratified(population, n, rng, hp_oversampling, min_per_stratum):
    if not math.isfinite(hp_oversampling) or hp_oversampling <= 0:
        raise ValueError("hp_oversampling must be finite and positive")
    if min_per_stratum < 1 or not 1 <= n <= len(population):
        raise ValueError("expected a positive stratum floor and sample size within the population")
    strata = defaultdict(list)
    if len({row["egid"] for row in population}) != len(population):
        raise ValueError("population EGIDs must be unique")
    for row in sorted(population, key=lambda row: row["egid"]):
        strata[_stratum(row)].append(row)
    keys = sorted(strata)
    sizes = {key: len(strata[key]) for key in keys}
    allocation = {key: min(min_per_stratum, sizes[key]) for key in keys}
    floor = sum(allocation.values())
    if floor > n:
        raise ValueError(f"sample size {n} cannot cover the {floor}-building stratum floor")

    weights = {
        key: sizes[key] * (hp_oversampling if key[2] == "HeatPump" else 1.0)
        for key in keys
    }
    _allocate_remaining(sizes, allocation, n - floor, weights)

    sample = []
    for key in keys:
        size, draws = sizes[key], allocation[key]
        for row in rng.sample(strata[key], draws):
            sample.append(dict(row, N_h=size, n_h=draws, pi_h=draws / size, w_h=size / draws))
    return sorted(sample, key=lambda row: row["egid"])


def _allocate_remaining(sizes, allocation, remaining, weights):
    """Capped highest averages with lexicographic tie-breaking."""
    queue = [(-weights[key] / (allocation[key] + 1), key)
             for key in allocation if allocation[key] < sizes[key]]
    heapq.heapify(queue)
    for _ in range(remaining):
        _, key = heapq.heappop(queue)
        allocation[key] += 1
        if allocation[key] < sizes[key]:
            heapq.heappush(queue, (-weights[key] / (allocation[key] + 1), key))


def _index_egids(rows, name):
    index = {row["egid"]: row for row in rows}
    if len(index) != len(rows) or "" in index:
        raise ValueError(f"{name} EGIDs must be nonempty and unique")
    return index


def _design_stratum(*parts):
    return "|".join(map(str, parts))


def _new_build_cell(row):
    tier = LOCATION_BY_COMMUNE.get(str(row["id_city"]))
    kind = row["class"]
    if tier is None or kind not in {"SFH", "MFH"}:
        raise ValueError(f"unknown STALAN2012 tier or native class for EGID {row['egid']}")
    return tier, kind


def _design_values(row):
    return {field: parse(str(row[field])) for field, parse in
            zip(DESIGN_FIELDS, (int, int, float, float), strict=True)}


def _check_design_weights(frame_sizes, sampled_groups):
    if frame_sizes.keys() != sampled_groups.keys():
        raise ValueError("the sample must represent every design stratum in the frame")
    for key, size in frame_sizes.items():
        rows = sampled_groups[key]
        draws = len(rows)
        if not 1 <= draws <= size:
            raise ValueError(f"invalid draw or frame size for design stratum {key}")
        expected = (size, draws, draws / size, size / draws)
        if any(tuple(row[field] for field in DESIGN_FIELDS) != expected for row in rows):
            raise ValueError(f"invalid inclusion probabilities or weights for design stratum {key}")
        # Each stored weight is the binary float nearest to size / draws.
        if abs(math.fsum(row["w_h"] for row in rows) - size) > math.ulp(size):
            raise ValueError(f"design weights do not expand to frame size for stratum {key}")


def coupled_sample(
    population: Sequence[dict],
    reference_population: Sequence[dict],
    frozen_sample: Sequence[dict],
    *,
    new_build_n: int = 170,
    seed: int = 0,
    thermal_seed: int = 0,
) -> list[dict[str, Any]]:
    """Reuse the reference existing-stock design and draw new builds in target cells."""
    target = _index_egids(population, "target population")
    reference = _index_egids(reference_population, "reference population")
    frozen = _index_egids(frozen_sample, "frozen sample")
    existing = {egid for egid, row in reference.items() if not row["is_new_build"]}
    if existing != {egid for egid, row in target.items() if not row["is_new_build"]}:
        raise ValueError("reference and target existing EGID sets differ")

    stock_by_stratum = defaultdict(set)
    for row in reference_population:
        stock_by_stratum[_stratum(row)].add(row["is_new_build"])
    if any(len(flags) > 1 for flags in stock_by_stratum.values()):
        raise ValueError("reference design stratification mixes existing and new buildings")

    reference_sizes = Counter(_stratum(reference[egid]) for egid in existing)
    reference_draw = defaultdict(list)
    draw = []
    for egid, row in frozen.items():
        if egid not in reference or _bool(str(row["is_new_build"])) != reference[egid]["is_new_build"]:
            raise ValueError(f"frozen sample disagrees with the reference frame for EGID {egid}")
        if egid not in existing:
            continue
        key = _stratum(dict(row, is_new_build=False, pvAdopted=_bool(str(row["pvAdopted"]))))
        if key != _stratum(reference[egid]):
            raise ValueError(f"frozen sample stratum disagrees with the reference frame for EGID {egid}")
        weights = _design_values(row)
        sampled = dict(target[egid], **weights, design_stratum=_design_stratum(*key),
                       sampling_component=COUPLED_EXISTING)
        draw.append(sampled)
        reference_draw[key].append(sampled)
    _check_design_weights(reference_sizes, reference_draw)
    if math.fsum(row["w_h"] for row in draw) != len(existing):
        raise ValueError("coupled existing weights do not sum to the existing frame size")

    cells = defaultdict(list)
    for row in population:
        if row["is_new_build"]:
            cells[_new_build_cell(row)].append(row)
    sizes = {cell: len(rows) for cell, rows in cells.items()}
    allocation = {cell: min(sizes[cell], max(5, len({_stratum(row) for row in rows})))
                  for cell, rows in cells.items()}
    floor = sum(allocation.values())
    if not floor <= new_build_n <= sum(sizes.values()):
        raise ValueError(f"new-build sample size {new_build_n} must cover {floor} floor draws "
                         f"and fit within {sum(sizes.values())} buildings")
    _allocate_remaining(sizes, allocation, new_build_n - floor, sizes)
    rng = random.Random(seed)
    for cell in sorted(cells):
        for row in _draw_stratified(cells[cell], allocation[cell], rng, 2.0, 1):
            draw.append(dict(row, design_stratum=_design_stratum(*cell, *_stratum(row)),
                             sampling_component=NEW_BUILD_STRATIFIED))

    medians = era_per_dwelling_medians(population)
    return [assign_proxy_thermal_parameters(row, thermal_seed=thermal_seed, era_per_dw_medians=medians)
            for row in sorted(draw, key=lambda row: row["egid"])]


@lru_cache(maxsize=1)
def _mass_priors() -> dict:
    return geak_priors()


def era_per_dwelling_medians(population: Sequence[dict]) -> dict[tuple[str, ...], float]:
    """Median normal ERA per dwelling, by inventory class and period, then class."""
    groups = defaultdict(list)
    for row in population:
        area = row.get("area_era_m2_observed")
        kind = row.get("class")
        if area is None or not math.isfinite(area) or not kind:
            continue
        per_dwelling = area / row["dwelling_count"]
        if per_dwelling >= 25.0:
            groups[kind,].append(per_dwelling)
            if row.get("period"):
                groups[kind, row["period"]].append(per_dwelling)
    return {key: median(values) for key, values in groups.items()}


def effective_h_spec(raw_h_W_m2K: float, renovation_state: str) -> float:
    """Reduce excess specific heat loss above the modern envelope floor."""
    retained = {"LR": 0.80, "HR": 0.35}.get(renovation_state)
    if retained is None:
        return raw_h_W_m2K
    return 0.83 + retained * max(raw_h_W_m2K - 0.83, 0.0)


def assign_proxy_thermal_parameters(building: dict, *, thermal_seed: int = 0,
                                    era_per_dw_medians: dict[tuple[str, ...], float] | None = None) -> dict:
    """Assign a renovation-adjusted QBuildings loss proxy and a GEAK2009 mass draw."""
    kind = building["dwelling_class"]
    dwellings = building["dwelling_count"]
    year = building["construction_year"]
    proxy_year = year if year is not None else (2025 if building["is_new_build"] else 1985)
    raw_period = next(period for period, end in zip(
        QB_ERA_H_SIGNATURE_KW_M2_K, _QB_PERIOD_END, strict=True
    ) if proxy_year <= end)
    geak_period, _ = normalize_period(raw_period)
    geak_kind = "SFH" if kind == "SFH" else "MFH"
    priors = _mass_priors()[geak_kind, geak_period]["probabilities"]
    _, mass_class = draw_mass_class(
        priors, thermal_seed=thermal_seed, realization_id="herus2050",
        canonical_building=building["egid"],
    )
    obs_area = building.get("area_era_m2_observed")
    obs_area = float(obs_area) if obs_area not in (None, "") else None
    if obs_area is not None and math.isfinite(obs_area):
        area = obs_area
        area_source = "building_inventory_era"
        if obs_area / dwellings < 20.0:
            floors = float(building.get("num_floors") or 0.0)
            footprint = float(building.get("area_footprint_m2") or 0.0)
            geom_est = 0.85 * floors * footprint
            if floors > 0 and footprint > 0 and math.isfinite(geom_est) and geom_est / dwellings >= 25.0:
                area = geom_est
                area_source = "building_inventory_era_repaired_geom"
            else:
                medians = era_per_dw_medians or {}
                inventory_class = building.get("class")
                area = dwellings * medians.get((inventory_class, building.get("period")),
                                              medians.get((inventory_class,), _AREA_PER_DWELLING_M2[kind]))
                area_source = "building_inventory_era_repaired_dwellings"
    else:
        area = _AREA_PER_DWELLING_M2[kind] * dwellings
        area_source = "dwelling_class_proxy"
    obs_roof = building.get("area_roof_solar_m2_observed")
    obs_kw = building.get("installed_capacity_kW_observed")
    if obs_roof is not None and math.isfinite(float(obs_roof)) and float(obs_roof) > 0.0:
        roof_solar_m2 = float(obs_roof)
        roof_source = "building_inventory_sonnendach"
    elif building.get("pvAdopted") and obs_kw is not None and math.isfinite(float(obs_kw)) and float(obs_kw) > 0.0:
        # 127 existing PV buildings carry observed installed_capacity_kW despite 0 Sonnendach area;
        # map back via HERUS's 0.10 kWp/m² (50% × 0.20) so PV50 reproduces observed kWp exactly.
        roof_solar_m2 = float(obs_kw) / 0.10
        roof_source = "pv_registry_installed_kw"
    elif obs_roof is not None and math.isfinite(float(obs_roof)) and float(obs_roof) >= 0.0:
        roof_solar_m2 = float(obs_roof)
        roof_source = "building_inventory_sonnendach"
    else:
        roof_solar_m2 = _ROOF_SOLAR_PER_DWELLING_M2[kind] * dwellings
        roof_source = "dwelling_class_proxy"
    h_raw = 1000.0 * QB_ERA_H_SIGNATURE_KW_M2_K[raw_period]
    h_eff = effective_h_spec(h_raw, building.get("renovationState", "NotRenovated"))
    ua = h_eff * area
    capacity = specific_capacity(mass_class, "geak2009") * area
    emitter = "underfloor" if building["is_new_build"] else "radiator"
    split = build_iso_2r2c_params(area, ua, capacity, emitter_kind=emitter)
    reversible = building["heatingSystem"] == "HeatPump"
    thermal_src = (
        "herus_inventory_era_qbuildings_geak2009"
        if area_source.startswith("building_inventory_era")
        else "herus_proxy_qbuildings_geak2009"
    )
    return dict(
        building,
        area_m2=area, area_source=area_source, area_era_m2_raw=obs_area,
        area_roof_solar_m2=roof_solar_m2, roof_solar_source=roof_source,
        ua_W_K=ua, ua_W_K_unrenovated=h_raw * area, h_spec_W_m2K=h_eff, c_J_K=capacity,
        construction_era=raw_period, construction_year_proxy=proxy_year,
        mass_class=mass_class, emitter_kind=emitter,
        cooling_enabled=reversible,
        cooling_capacity_W=30.0 * area if reversible else 0.0,
        cooling_cop=3.0,
        thermal_parameter_source=thermal_src,
        **split.model_dump(),
    )


def _validated_design(population, sample):
    """Validate the design in the frame on which the draw was made."""
    frame = _index_egids(population, "population")
    _index_egids(sample, "sample")
    population_sizes = Counter(map(_stratum, population))
    sample_sizes = Counter(map(_stratum, sample))
    coupled = any("sampling_component" in row for row in sample)
    sampled_groups = defaultdict(list)
    for row in sample:
        original = frame.get(row["egid"])
        key = _stratum(row)
        if original is None or _stratum(original) != key:
            raise ValueError(f"sample disagrees with the target frame for EGID {row['egid']}")
        if coupled:
            component = NEW_BUILD_STRATIFIED if row["is_new_build"] else COUPLED_EXISTING
            design = row.get("design_stratum", "")
            if (row.get("sampling_component") != component
                    or (component == NEW_BUILD_STRATIFIED and
                        design != _design_stratum(*_new_build_cell(original), *key))
                    or (component == COUPLED_EXISTING and not design.startswith("False|"))):
                raise ValueError(f"invalid design stratum or sampling component for EGID {row['egid']}")
            key = design
        sampled_groups[key].append(row)

    if coupled:
        design_sizes = Counter(_design_stratum(*_new_build_cell(row), *_stratum(row))
                               for row in population if row["is_new_build"])
        existing_sizes = {key: rows[0]["N_h"] for key, rows in sampled_groups.items() if key.startswith("False|")}
        if sum(existing_sizes.values()) != sum(not row["is_new_build"] for row in population):
            raise ValueError("existing design stratum sizes do not cover the existing frame")
        design_sizes.update(existing_sizes)
        _check_design_weights(design_sizes, sampled_groups)
    else:
        _check_design_weights(population_sizes, sampled_groups)
    return population_sizes, sample_sizes, coupled, sampled_groups


def validate_sample(population: Sequence[dict], sample: Sequence[dict]) -> dict:
    """Compare known frame totals with their Horvitz–Thompson estimates."""
    population_sizes, sample_sizes, coupled, sampled_groups = _validated_design(population, sample)
    if coupled and math.fsum(row["w_h"] for row in sample) != len(population):
        raise ValueError("coupled sample weights do not sum to the population size")
    measures = {
        "buildings": lambda r: 1,
        "matched_households": lambda r: r["matched_household_count"],
        "dwellings": lambda r: r["dwelling_count"],
        "new_buildings": lambda r: r["is_new_build"],
        "pv_buildings": lambda r: r["pvAdopted"],
    }
    for heating in ("HeatPump", "DistrictHeating", "Other"):
        measures[heating] = lambda r, heating=heating: r["heatingSystem"] == heating
    for kind in _AREA_PER_DWELLING_M2:
        measures[kind] = lambda r, kind=kind: r["dwelling_class"] == kind
    totals = {}
    for name, measure in measures.items():
        truth = sum(measure(row) for row in population)
        estimate = math.fsum(row["w_h"] * measure(row) for row in sample)
        totals[name] = {"population": truth, "weighted": estimate, "error": estimate - truth}
    report = {
        "population_n": len(population),
        "sample_n": len(sample),
        "population_grid_cells": len({(r["grid_x"], r["grid_y"]) for r in population}),
        "sample_grid_cells": len({(r["grid_x"], r["grid_y"]) for r in sample}),
        "population_unmatched_buildings": sum(not r["matched_household_count"] for r in population),
        "totals": totals,
        "strata": [
            {**dict(zip(STRATUM_FIELDS, key)), "N_h": size, "n_h": sample_sizes[key]}
            for key, size in sorted(population_sizes.items())
        ],
    }
    if coupled:
        report["design_strata"] = [
            {"design_stratum": key, "sampling_component": rows[0]["sampling_component"],
             **{field: rows[0][field] for field in DESIGN_FIELDS},
             "weighted_buildings": math.fsum(row["w_h"] for row in rows)}
            for key, rows in sorted(sampled_groups.items())
        ]
        report["sampling_components"] = dict(Counter(row["sampling_component"] for row in sample))
        cell_samples = Counter(_new_build_cell(row) for row in sample if row["is_new_build"])
        cell_sizes = Counter(_new_build_cell(row) for row in population if row["is_new_build"])
        report["new_build_cells"] = [dict(location_tier=tier, **{"class": kind}, population_n=size,
                                          sample_n=cell_samples[tier, kind])
                                     for (tier, kind), size in sorted(cell_sizes.items())]
    return report


def _transfer_frames(target_population, reference_population):
    target = _index_egids(target_population, "target population")
    reference = _index_egids(reference_population, "reference population")
    if not target or target.keys() != reference.keys():
        raise ValueError("target and reference population EGID sets differ or are empty")
    return target, reference


def transfer_sample(target_population, reference_population, frozen_sample, *, thermal_seed=0):
    """Move an entire frozen draw to another adoption frame, without redrawing new builds."""
    target, reference = _transfer_frames(target_population, reference_population)
    frozen = _index_egids(frozen_sample, "frozen sample")
    medians = era_per_dwelling_medians(target_population)
    sample = []
    for egid, row in frozen.items():
        source = reference.get(egid)
        if source is None or any(str(row[k]) != str(source[k]) for k in STRATUM_FIELDS):
            raise ValueError(f"frozen sample disagrees with reference frame for EGID {egid}")
        if ("sampling_component" in row) != ("design_stratum" in row):
            raise ValueError(f"incomplete frozen design provenance for EGID {egid}")
        draw = dict(target[egid], **_design_values(row), sampling_component=TRANSFERRED_DESIGN,
                    design_origin=row.get("sampling_component", "stratified"),
                    design_stratum=row.get("design_stratum", _design_stratum(*_stratum(source))))
        sample.append(assign_proxy_thermal_parameters(draw, thermal_seed=thermal_seed,
                                                      era_per_dw_medians=medians))
    validate_transferred_sample(target_population, reference_population, sample)
    return sample


def validate_transferred_sample(target_population, reference_population, sample):
    """Check inclusion probabilities on the original design and estimate target totals.

    The coupled existing-stock stratum predates even the 2% reference snapshot.
    Reconstruct the reference draw so its recorded strata survive both transfers.
    Accept typed rows as well as rows read back with csv.DictReader.
    """
    target, reference = _transfer_frames(target_population, reference_population)
    _index_egids(sample, "transferred sample")
    original, draw = [], []
    for row in sample:
        egid = row["egid"]
        if egid not in target or row.get("sampling_component") != TRANSFERRED_DESIGN:
            raise ValueError(f"invalid transferred sample for EGID {egid}")
        for field in (*STRATUM_FIELDS, "raw_heating_system", "renovationState", "dwelling_count",
                      "grid_x", "grid_y"):
            if field in target[egid] and str(row.get(field)) != str(target[egid][field]):
                raise ValueError(f"transferred {field} disagrees with target for EGID {egid}")
        weights = _design_values(row)
        source = dict(reference[egid], **weights)
        origin = row.get("design_origin")
        if origin == "stratified":
            if row.get("design_stratum") != _design_stratum(*_stratum(source)):
                raise ValueError(f"invalid reference design stratum for EGID {egid}")
        elif origin in (COUPLED_EXISTING, NEW_BUILD_STRATIFIED):
            source.update(sampling_component=origin, design_stratum=row["design_stratum"])
        else:
            raise ValueError(f"invalid design origin for EGID {egid}")
        original.append(source)
        draw.append(dict(target[egid], **weights))

    _validated_design(reference_population, original)
    if abs(math.fsum(r["w_h"] for r in draw) - len(target)) > math.ulp(len(target)):
        raise ValueError("transferred weights do not expand to the target population")
    measures = {
        "buildings": lambda r: 1,
        "dwellings": lambda r: r["dwelling_count"],
        "pv_buildings": lambda r: r["pvAdopted"],
        "renovated_buildings": lambda r: r.get("renovationState") in {"LR", "HR"},
    }
    for heating in ("HeatPump", "DistrictHeating", "Other"):
        measures[heating] = lambda r, heating=heating: r["heatingSystem"] == heating
    totals = {}
    for name, measure in measures.items():
        truth = sum(map(measure, target_population))
        estimate = math.fsum(row["w_h"] * measure(row) for row in draw)
        totals[name] = dict(population=truth, weighted=estimate, error=estimate - truth,
                            relative_error=(estimate - truth) / truth if truth else None)
    sizes = Counter(map(_stratum, target_population))
    counts = Counter(map(_stratum, draw))
    return dict(population_n=len(target), sample_n=len(draw), totals=totals,
                design_origins=dict(Counter(r["design_origin"] for r in sample)),
                strata=[dict(zip(STRATUM_FIELDS, key), N_h=size, n_h=counts[key])
                        for key, size in sorted(sizes.items())])


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--herus-root", type=Path, default=Path("HERUS_ABM_data"))
    parser.add_argument("--growth", choices=("1pct", "2pct"), default="1pct")
    parser.add_argument("--scenario", choices=("TE", "M1M2M3"), default="M1M2M3")
    parser.add_argument("--herus-seed", type=int, default=20000, help="seed in the HERUS snapshot")
    parser.add_argument("--seed", type=int, default=0, help="building sample random seed")
    parser.add_argument("--thermal-seed", type=int, default=0, help="building mass-class random seed")
    parser.add_argument("--n", type=int, default=480)
    parser.add_argument("--hp-oversampling", type=float, default=2.0)
    parser.add_argument("--min-per-stratum", type=int, default=1)
    parser.add_argument("--buildings-table", type=Path, help="replacement snapshot or building inventory")
    parser.add_argument("--households-table", type=Path)
    parser.add_argument("--couple-existing-from", type=Path)
    parser.add_argument("--new-build-n", type=int, default=170, help="new-build draws when coupling")
    parser.add_argument("--couple-reference-growth", choices=("1pct", "2pct"), default="1pct")
    parser.add_argument("--couple-reference-scenario", choices=("M1M2M3", "TE"), default="M1M2M3")
    parser.add_argument("--couple-reference-seed", type=int, help="defaults to --herus-seed")
    parser.add_argument("--output-csv", "--output", type=Path, default=Path("herus_sample.csv"))
    parser.add_argument("--validation-json", type=Path,
                        help="defaults to sample_validation.json beside a coupled sample")
    args = parser.parse_args(argv)
    frozen = args.couple_existing_from
    if args.validation_json is None:
        args.validation_json = (Path("herus_sample_validation.json") if frozen is None
                                else args.output_csv.with_name("sample_validation.json"))
    if frozen is not None:
        for path in (args.output_csv, args.validation_json):
            if path.resolve() == frozen.resolve() or (path.exists() and frozen.exists() and path.samefile(frozen)):
                parser.error("output must not overwrite --couple-existing-from")
    population = load_herus_population(
        args.herus_root, growth=args.growth, scenario=args.scenario,
        herus_seed=args.herus_seed, buildings_table=args.buildings_table,
        households_table=args.households_table,
    )
    if frozen is None:
        draw = stratified_sample(
            population, args.n, seed=args.seed, hp_oversampling=args.hp_oversampling,
            min_per_stratum=args.min_per_stratum,
        )
        medians = era_per_dwelling_medians(population)
        sample = [assign_proxy_thermal_parameters(row, thermal_seed=args.thermal_seed,
                                                  era_per_dw_medians=medians) for row in draw]
    else:
        reference_seed = args.herus_seed if args.couple_reference_seed is None else args.couple_reference_seed
        reference = load_herus_population(
            args.herus_root, growth=args.couple_reference_growth,
            scenario=args.couple_reference_scenario, herus_seed=reference_seed,
        )
        with frozen.open(newline="", encoding="utf-8-sig") as handle:
            frozen_rows = list(csv.DictReader(handle))
        sample = coupled_sample(population, reference, frozen_rows, new_build_n=args.new_build_n,
                                seed=args.seed, thermal_seed=args.thermal_seed)
    validation = validate_sample(population, sample)
    validation["design"] = {
        "growth": args.growth, "scenario": args.scenario, "herus_seed": args.herus_seed,
        "sample_seed": args.seed, "thermal_seed": args.thermal_seed,
        "hp_oversampling": args.hp_oversampling, "min_per_stratum": args.min_per_stratum,
        "buildings_table_override": str(args.buildings_table) if args.buildings_table else None,
    }
    if frozen is not None:
        validation["design"].update(
            couple_existing_from=str(frozen), reference_growth=args.couple_reference_growth,
            reference_scenario=args.couple_reference_scenario, reference_herus_seed=reference_seed,
            new_build_n=args.new_build_n, hp_oversampling=2.0, min_per_stratum=1,
        )
    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    args.validation_json.parent.mkdir(parents=True, exist_ok=True)
    with args.output_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(sample[0]))
        writer.writeheader()
        writer.writerows(sample)
    args.validation_json.write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
