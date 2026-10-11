"""Build local derived artifacts (NOT committed): entity crosswalk, the
``derived_local`` fixture package and hash bookkeeping.

Run::

    PYTHONPATH=src python -m urban_energy.behavior.adapters.build_derived \
        --raw-dir data/local/raw --out-dir data/local/derived

Outputs (all under ``--out-dir``, private):

- ``entity_crosswalk.csv``        legacy identity table + verification report
- ``entity_crosswalk_verify.json``
- ``derived_fixture/``            15-25 household anonymized export candidate
- ``derived_fixture/manifest.json``

The committed script is the provenance; the *output* contains source-derived
ids and stays out of git.  Substitute fixture ids (``fx_h###``/``fx_b###``/
``fx_s###``/``fx_p###``) are used; coordinates, addresses, biographies,
profiles and thoughts are stripped; only values needed by the adapters and
the survey-feedback policy are kept.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from .crosswalk import (
    build_crosswalk,
    match_trace_ids_to_personas,
    verify_crosswalk,
    write_crosswalk_csv,
)
from .data_quality import load_household_csv
from .trace import sha256_file

TRANSFORM_VERSION = "m3_derived_v1"

# household selection: cover heat pump / direct electric / gas / oil /
# district / biomass + individual & collective control + known bad-data ids
HEATING_WANTED = {
    "Heat pumps": 4, "Electricity": 3, "Gas": 3, "Heating Oil": 3,
    "District heating": 3, "Biomass (Wood, pellets)": 1,
}
BAD_DATA_IDS = ["358", "669", "153", "255", "805", "889", "2", "3", "44", "554"]

SURVEY_POLICY_COLS = [
    "comfort_winter", "comfort_summer", "heating_system_set_point",
    "temperature_range_set_point_change",
    "willingness_change_set_point_morning_6am-11am",
    "willingness_change_set_point_afternoon_11am-4pm",
    "willingness_change_set_point_evening_4pm-8pm",
    "willingness_change_set_point_Night_8pm-6am",
    "willingness_DR", "Heating_control",
    "heating_system_set_point_control", "cooling_needs",
    "heating_system_set_point_change_time",
]

HH_KEEP_COLS = [
    "household_id", "Total_number_members", "floor_area_m2", "rooms",
    "energy_source_space_heating", "space_heating_system",
    "energy_source_hot_water", "Heating_control", "house_type",
    "housing_type", "building_age_band",
]
QB_KEEP_COLS = [
    "qb_egid", "qb_area_era_m2", "qb_source_heating", "qb_system_heating",
    "qb_energy_heating_2024_kWh_y", "qb_thermal_specific_capacity_Wh_m2_K",
    "qb_thermal_transmittance_signature_kW_m2_K",
    "qb_power_heating_signature_kW", "qb_temperature_interior_C",
]
MINI15_COLS = [
    "household_id", "hour", "time", "interval_minutes", "occupancy",
    "sleeping", "refrigerator_kw", "washer_kw", "dryer_kw",
    "shared_washer_kw", "shared_dryer_kw", "electric_stove_kw", "oven_kw",
    "dishwasher_kw", "television_kw", "desktop_and_laptop_kw", "total_kw",
]


def _select_households(hh_rows: list[dict], load_ids: set[str],
                       limit: int = 20) -> list[str]:
    picked: list[str] = []
    per_source: dict[str, int] = {}
    for r in hh_rows:
        src = (r.get("energy_source_space_heating") or "").strip()
        want = HEATING_WANTED.get(src, 0)
        hid = r["household_id"]
        if (per_source.get(src, 0) < want and hid in load_ids
                and hid not in BAD_DATA_IDS and len(picked) < limit):
            picked.append(hid)
            per_source[src] = per_source.get(src, 0) + 1
    return picked


def build_crosswalk_artifacts(raw_dir: Path, out_dir: Path) -> dict:
    survey = raw_dir / "households" / "data_survey_for_llm.csv"
    agents = raw_dir / "personas" / "agentsV3.json"
    hh = raw_dir / "households" / "hvac_flexibility_household_dataset.csv"
    qb = raw_dir / "households" / \
        "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv"
    trace = raw_dir / "traces" / "result48h.csv"

    personas = json.load(open(agents, encoding="utf-8"))
    trace_map = match_trace_ids_to_personas(trace, personas)
    rows = build_crosswalk(survey, agents, hh, qb,
                           trace_persona_map=trace_map)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_crosswalk_csv(rows, out_dir / "entity_crosswalk.csv")
    survey_rows = load_household_csv(survey)
    hh_rows = load_household_csv(hh)
    report = verify_crosswalk(rows, survey_rows, hh_rows)
    report["source_hashes"] = {
        "survey": sha256_file(survey), "agents": sha256_file(agents),
        "household": sha256_file(hh), "qb": sha256_file(qb),
        "trace48h": sha256_file(trace)}
    report["trace_id_map"] = trace_map
    (out_dir / "entity_crosswalk_verify.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8")
    return report


def build_derived_fixture(raw_dir: Path, out_dir: Path,
                          n_households: int = 20) -> dict:
    """Anonymized 15-25 household export candidate with substitute ids."""
    hh_path = raw_dir / "households" / "hvac_flexibility_household_dataset.csv"
    qb_path = raw_dir / "households" / \
        "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv"
    m15_path = raw_dir / "households" / "hvac_flexibility_15min_dataset.csv"
    survey_path = raw_dir / "households" / "data_survey_for_llm.csv"

    hh_rows = load_household_csv(hh_path)
    qb_rows = load_household_csv(qb_path)
    survey_rows = load_household_csv(survey_path)

    load_ids: set[str] = set()
    with open(m15_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            load_ids.add(row["household_id"])

    picked = _select_households(hh_rows, load_ids, n_households)
    # always include a small set of bad-data exemplars (when present)
    for b in BAD_DATA_IDS[:4]:
        if b not in picked and any(r["household_id"] == b for r in hh_rows):
            picked.append(b)
    picked = sorted(set(picked), key=int)

    hid_to_fx = {h: f"fx_h{ix + 1:03d}" for ix, h in enumerate(picked)}
    idx = {r["household_id"]: i for i, r in enumerate(hh_rows)}
    qb_by_hh = {r["household_id"]: r for r in qb_rows}
    egid_fx: dict[str, str] = {}

    def fx_building(egid: str) -> str:
        if not egid:
            return ""
        if egid not in egid_fx:
            egid_fx[egid] = f"fx_b{len(egid_fx) + 1:03d}"
        return egid_fx[egid]

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) household numeric/thermal table (no names/addresses/coords)
    with open(out_dir / "derived_households.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["fx_household_id", "fx_building_id"] + HH_KEEP_COLS[1:]
                   + QB_KEEP_COLS[1:])
        for hid in picked:
            r = hh_rows[idx[hid]]
            q = qb_by_hh.get(hid, {})
            w.writerow([hid_to_fx[hid], fx_building(
                (q.get("qb_egid") or "").strip())]
                + [r.get(c, "") for c in HH_KEEP_COLS[1:]]
                + [q.get(c, "") for c in QB_KEEP_COLS[1:]])

    # 2) 15-min load subset
    wanted = set(picked)
    with open(m15_path, newline="", encoding="utf-8") as fin, \
            open(out_dir / "derived_hvac15min.csv", "w", newline="",
                 encoding="utf-8") as fout:
        r = csv.DictReader(fin)
        w = csv.DictWriter(fout, fieldnames=MINI15_COLS)
        w.writeheader()
        for row in r:
            if row["household_id"] in wanted:
                w.writerow({**{c: row.get(c, "") for c in MINI15_COLS},
                            "household_id": hid_to_fx[row["household_id"]]})

    # 3) survey policy subset (substitute ids; categories kept, no free text
    #    beyond declared survey fields, no names/biography)
    with open(out_dir / "derived_survey_policy.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["fx_survey_id", "fx_persona_id", "fx_household_id"]
                   + SURVEY_POLICY_COLS)
        for hid in picked:
            i = idx[hid]
            s = survey_rows[i]
            w.writerow([f"fx_s{i + 1:03d}", f"fx_p{i + 1:03d}", hid_to_fx[hid]]
                       + [s.get(c, "") for c in SURVEY_POLICY_COLS])

    # 4) crosswalk subset + one intentionally arithmetic-wrong row
    with open(out_dir / "derived_crosswalk.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["fx_survey_id", "fx_persona_id", "fx_household_id",
                    "mapping_method", "verification_status"])
        for hid in picked:
            i = idx[hid]
            w.writerow([f"fx_s{i + 1:03d}", f"fx_p{i + 1:03d}", hid_to_fx[hid],
                        "file_order_attribute_verified", "verified"])
        bad_i = idx[picked[min(5, len(picked) - 1)]]
        wrong_h = picked[(picked.index(picked[min(5, len(picked) - 1)]) + 1)
                         % len(picked)]
        w.writerow([f"fx_s{bad_i + 1:03d}", f"fx_p{bad_i + 1:03d}",
                    hid_to_fx[wrong_h],
                    "arithmetic_id_minus_1_INJECTED_ERROR",
                    "expected_fail"])

    manifest = {
        "transform_version": TRANSFORM_VERSION,
        "id_namespace": "derived_fixture_fx_v1",
        "source_hashes": {
            "household": sha256_file(hh_path),
            "qbuilding": sha256_file(qb_path),
            "hvac15min": sha256_file(m15_path),
            "survey": sha256_file(survey_path)},
        "households": len(picked),
        "source_household_ids": picked,
        "notes": [
            "substitute ids only; coordinates/addresses/names/biographies/"
            "profiles/thoughts stripped",
            "one row of derived_crosswalk.csv is an intentionally wrong "
            "arithmetic join to expose id-1 style errors",
            "total_kw kept authoritative aggregate; composition unverified",
            "shared fx_building_id does NOT imply verified heating coupling",
        ],
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2),
                                           encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--raw-dir", default="data/local/raw")
    ap.add_argument("--out-dir", default="data/local/derived")
    ap.add_argument("--n-households", type=int, default=20)
    ap.add_argument("--skip-fixture", action="store_true")
    args = ap.parse_args(argv)
    raw, out = Path(args.raw_dir), Path(args.out_dir)
    rep = build_crosswalk_artifacts(raw, out)
    print("crosswalk:", json.dumps({k: rep[k] for k in
          ("rows", "verified_rows", "post_row10_samples_checked",
           "arithmetic_disproof_count", "ok")}, indent=2))
    if not args.skip_fixture:
        man = build_derived_fixture(raw, out / "derived_fixture",
                                    args.n_households)
        print("derived fixture households:", man["households"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
