"""Run the five paired regional baseline ablations on one fixed sample."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import numpy as np

from . import regional_480 as study
from .herus_sampler import _AREA_PER_DWELLING_M2
from .thermal_recipes import QB_ERA_H_SIGNATURE_KW_M2_K, specific_capacity


class Stage(NamedTuple):
    name: str
    repaired_era: bool
    renovation_coupling: bool
    damped_heating_season: bool
    evening_ventilation_ach: float = study.EVENING_VENTILATION_ACH


STAGES = (
    Stage("A0_legacy_baseline", False, False, False),
    Stage("A1_era_repair", True, False, False),
    Stage("A2_renov_ua", True, True, False),
    Stage("A3_heating_season_prod", True, True, True),
    Stage("A4_no_evening_vent", True, True, True, 0.0),
)
WINTER_ARMS = ("baseline", "direct_2h_sync", "direct_2h_staggered", "direct_5h")
REGENER_CATALOGUE = "https://viageo.ch/catalogue/donnee/300579"


def stage_rows(sample, stage):
    """Change only the stage's thermal inputs, preserving sample identity and mass draws."""
    if stage.renovation_coupling:
        return sample
    rows = []
    for building in sample:
        area = building["area_m2"]
        if not stage.repaired_era:
            raw = float(building["area_era_m2_raw"] or 0.0)
            area = (raw if math.isfinite(raw) and raw > 0.0 else
                    _AREA_PER_DWELLING_M2[building["dwelling_class"]] * building["dwelling_count"])
        h_raw = 1000.0 * QB_ERA_H_SIGNATURE_KW_M2_K[building["construction_era"]]
        rows.append(dict(
            building, area_m2=area, ua_W_K=h_raw * area,
            c_J_K=specific_capacity(building["mass_class"], "geak2009") * area,
            cooling_capacity_W=30.0 * area if building["heatingSystem"] == "HeatPump" else 0.0,
        ))
    return rows


class AnnualHeat:
    """Streaming annual heat totals, building peaks and adjacent system ramps."""
    def __init__(self, weights):
        self.weights = weights
        self.mwh_per_building = np.zeros_like(weights)
        self.building_peak_W = np.zeros_like(weights)
        self.peak_W = 0.0
        self.max_ramp_W = 0.0
        self.last_W = None

    def update(self, heat):
        self.mwh_per_building += heat.sum(axis=0) * study.WH_MWH
        np.maximum(self.building_peak_W, heat.max(axis=0), out=self.building_peak_W)
        regional = study.weighted_power(heat, self.weights)
        self.peak_W = max(self.peak_W, regional.max())
        self.max_ramp_W = max(self.max_ramp_W, np.diff(regional).max(initial=0.0))
        if self.last_W is not None:
            self.max_ramp_W = max(self.max_ramp_W, regional[0] - self.last_W)
        self.last_W = regional[-1]


def load_regener(path):
    """Read positive annual useful space-heating needs in MWh, keyed by RegEner EGID."""
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if not {"egid", "useful_heat_mwh"}.issubset(reader.fieldnames or []):
            raise ValueError(f"{path} requires columns egid and useful_heat_mwh")
        reference = {}
        for row in reader:
            egid = row["egid"].strip()
            if not egid or egid in reference:
                raise ValueError(f"{path}: missing or duplicate RegEner EGID {egid!r}")
            raw = row["useful_heat_mwh"].strip()
            value = float(raw) if raw else 0.0
            if not math.isfinite(value) or value < 0.0:
                raise ValueError(f"{path}: invalid useful_heat_mwh for EGID {egid}")
            reference[egid] = value
    return reference


def week_comfort(stock, branch):
    air = branch.physics.air[:study.WEEK]
    occupied = branch.inputs.occupied[:study.WEEK]
    cold, hot = study.exposures(air, occupied)
    return study.comfort_totals(stock, air, occupied, cold, hot,
                               np.ones(len(stock.rows), dtype=bool), np.zeros_like(air))


def stage_metrics(stock, replay, reference_mwh):
    heat = AnnualHeat(stock.weight)
    annual, snapshots, _ = study.annual_baseline(stock, replay, observe_heat=heat.update)
    winter, summer = (
        study.run_week(stock, replay, week, snapshots[replay.weather.weeks[week]], arms)[0]
        for week, arms in (("winter", WINTER_ARMS), ("summer", ("baseline",)))
    )
    for week, branches in (("winter", winter), ("summer", summer)):
        stop = replay.weather.weeks[week] + study.WEEK + study.RECOVERY
        error = study.baseline_replay_error(branches["baseline"].physics.final, snapshots[stop])
        if error >= 1e-9:
            raise AssertionError(f"{week} baseline replay error {error} K")
    sync, staggered, five = (week_comfort(stock, winter[arm]) for arm in WINTER_ARMS[1:])
    summer_base = week_comfort(stock, summer["baseline"])
    total = annual["total"]
    comfort = total["comfort"]["all"]
    useful_heat_mwh = total["useful_heat_mwh_th"]
    matched = reference_mwh > 0.0
    paired_weights = stock.weight[matched]
    paired_regener = reference_mwh[matched] @ paired_weights
    paired_simulated = heat.mwh_per_building[matched] @ paired_weights
    return dict(
        useful_heat_gwh=useful_heat_mwh / 1000,
        eui_kwh_m2=1000 * useful_heat_mwh / (stock.weight @ stock.area),
        vs_regener_paired_pct=100 * (paired_simulated / paired_regener - 1) if paired_regener else None,
        jun_aug_heat_gwh=annual["seasonal"]["summer"]["useful_heat_mwh_th"] / 1000,
        hp_heat_gwh_e=total["hp_heating_mwh_e"] / 1000,
        hp_cool_gwh_e=total["hp_cooling_mwh_e"] / 1000,
        win_cool_mwh_e=annual["seasonal"]["winter"]["hp_cooling_mwh_e"],
        max_15min_heat_ramp_mw_th=heat.max_ramp_W / 1e6,
        heat_coincidence=study.ratio(heat.peak_W, stock.weight @ heat.building_peak_W),
        ann_cold19_dwkh=comfort["occupied_cold_dwelling_K_h"],
        ann_hot28_dwkh=comfort["occupied_hot_28_dwelling_K_h"],
        occ_mean_t_air_C=comfort["occupied_mean_t_air_C"],
        winter_2h_sync_cold19_dwkh=sync["occupied_cold_dwelling_K_h"],
        winter_2h_staggered_cold19_dwkh=staggered["occupied_cold_dwelling_K_h"],
        winter_5h_cold19_dwkh=five["occupied_cold_dwelling_K_h"],
        winter_2h_sync_min_t_C=sync["minimum_t_air_C"],
        winter_5h_min_t_C=five["minimum_t_air_C"],
        summer_base_hot28_dwkh=summer_base["occupied_hot_28_dwelling_K_h"],
    )


def run_audit(args):
    sample = study.load_sample(args.sample_csv, args.limit)
    if any("area_era_m2_raw" not in row for row in sample):
        raise ValueError("regenerate the sample with herus_sampler to include raw ERA")
    weather = study.load_weather(args.epw, args.solar_csv)
    survey, housing, apertures, _ = study.load_survey(args.survey_csv, args.raw_survey_csv, args.crosswalk_csv)
    pools = {season: study.load_profiles(args.appliance_root, season) for season in ("winter", "spring")}
    dwellings = study.assign_dwellings(sample, pools, survey, housing)
    replay = study.Replay.build(weather, pools, dwellings, args.weekend_enabled)
    if args.regener_csv:
        reference = load_regener(args.regener_csv)
        reference_source = "EGID-level RegEner useful_heat_mwh CSV"
    else:
        # PopSynth maps RegEner BESOINS_CH to this HERUS inventory column and
        # imputes gaps before export. The final inventory has no per-row flag.
        reference = {row["egid"]: float(row["energy_heating_kWh_y"] or 0.0) / 1000.0 for row in sample}
        reference_source = "HERUS inventory energy_heating_kWh_y (RegEner BESOINS_CH with PopSynth imputation)"
    reference_mwh = np.array([
        reference.get(row["egid"], 0.0) if not row["is_new_build"] else 0.0 for row in sample
    ])
    matched = np.isfinite(reference_mwh) & (reference_mwh > 0.0)
    if not matched.any():
        raise ValueError("no sampled existing EGIDs with positive reference space heat")
    reference_mwh[~matched] = 0.0
    rows = []
    for stage in STAGES:
        stock = study.Stock(stage_rows(sample, stage), dwellings, apertures,
                            damped_heating_season=stage.damped_heating_season,
                            evening_ventilation_ach=stage.evening_ventilation_ach)
        row = dict(stage=stage.name, **stage_metrics(stock, replay, reference_mwh))
        print(f"{stage.name} {row['useful_heat_gwh']:.3f} GWh_th, "
              f"{row['win_cool_mwh_e']:.6f} MWh_e winter cooling", flush=True)
        rows.append(row)
    weights = np.array([row["w_h"] for row in sample])
    return study.json_numbers(dict(
        sample_csv=str(args.sample_csv), sample_buildings=len(sample),
        sample_egid_weight_sha256=hashlib.sha256(
            json.dumps([(row["egid"], row["w_h"]) for row in sample]).encode()).hexdigest(),
        stages=rows,
        stage_settings=[stage._asdict() for stage in STAGES],
        regener=dict(
            catalogue=REGENER_CATALOGUE, input_csv=str(args.regener_csv or args.sample_csv),
            source=reference_source,
            matched_buildings=int(matched.sum()), weighted_reference_mwh=float(weights @ reference_mwh),
            percent_definition="100 × (HT simulation / HT RegEner − 1) on fixed existing EGIDs with positive reference.",
        ),
        definitions=dict(
            useful_heat="HT-weighted space heat across all carriers",
            eui="Useful heat divided by stage-specific HT-weighted ERA",
            winter_cooling="December, January and February baseline heat-pump cooling electricity",
            ramp="Largest upward change in regional useful heat over adjacent calendar-year 15-minute steps",
            coincidence="Regional coincident peak divided by the HT sum of individual building heat peaks",
            exposure="HT-weighted occupied dwelling degree-hours below 19°C or above 28°C",
            weekly="First seven days of the regional winter or summer evaluation week",
            minimum_temperature="Minimum end-of-step air temperature across all sampled buildings",
        ),
    ))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    study.add_study_input_arguments(parser)
    parser.add_argument("--regener-csv", type=Path,
                        help="RegEner EGID and useful_heat_mwh CSV, overriding the HERUS inventory reference")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    ledger = run_audit(args)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".baseline-ablation-", dir=args.output_dir) as staging:
        temporary = Path(staging)
        csv_path = temporary / "baseline_ablation.csv"
        json_path = temporary / "baseline_ablation.json"
        study.write_csv(csv_path, ledger["stages"])
        json_path.write_text(json.dumps(ledger, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                             encoding="utf-8")
        for path in (csv_path, json_path):
            path.replace(args.output_dir / path.name)


if __name__ == "__main__":
    main()
