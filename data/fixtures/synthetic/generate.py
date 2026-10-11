"""Regenerate the committed synthetic fixtures (fully fictional, safe for git).

Run:  python data/fixtures/synthetic/generate.py

Everything here is invented; no source survey/persona data is used.
Namespace: ``synthetic_fixture_v1``.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DAY = 86400


def trace_rows(agent: str, actions: dict[int, str], n: int = 288):
    """n snapshots on the legacy grid: day0 t=28801.. (96), day1 (144),
    day2 (48)."""
    grid = ([(0, 28801 + 600 * k) for k in range(96)]
            + [(1, 1 + 600 * k) for k in range(144)]
            + [(2, 1 + 600 * k) for k in range(48)])
    for i, (d, t) in enumerate(grid[:n]):
        yield {"id": agent, "day": d, "t": t,
               "action": actions.get(t % DAY, actions.get("default", "Rest at home"))}


def write_traces() -> None:
    (HERE / "traces").mkdir(exist_ok=True)
    # agent a: sleep->leave->work->home->sleep across midnight
    a_actions = {"default": "Relax on sofa and watch television"}
    for t in range(28801, 85801 + 1, 600):
        a_actions[t] = ("Fall asleep" if 28801 <= t < 57600
                        else "Continue sleeping soundly in bed")
    for t in range(1, 28201 + 1, 600):
        a_actions[t] = ("Continue sleeping soundly in bed" if t < 25201
                        else "Prepare for work and gather items")
    for t in range(28801, 57601, 600):
        a_actions[t] = "Begin focused work on desktop/laptop at workplace"
    b_actions = {"default": "Clean up after eating",
                 28801: "Commute from workplace to home",
                 29401: "Cook the meal", 30001: "Eat the prepared meal"}
    with open(HERE / "traces" / "synth_trace_48h.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "day", "t", "action"])
        w.writeheader()
        for r in trace_rows("s1", a_actions):
            w.writerow(r)
        for r in trace_rows("s2", b_actions):
            w.writerow(r)
    # a distinct second run on the same grid (different actions, own run_id)
    with open(HERE / "traces" / "synth_trace_24h.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "day", "t", "action"])
        w.writeheader()
        grid = ([(0, 28801 + 600 * k) for k in range(96)]
                + [(1, 1 + 600 * k) for k in range(48)])
        for (d, t) in grid:
            w.writerow({"id": "s1", "day": d, "t": t,
                        "action": "Sit on a bench and read a book"})
            w.writerow({"id": "s2", "day": d, "t": t,
                        "action": "Walk to workplace"})
    # result-style file with optional columns + embedded JSON
    import json as _json
    # the legacy files store a JSON string that itself contains JSON
    status = _json.dumps(_json.dumps({
        "status_summary": "sleep", "energy_wh_total": 12.5,
        "energy_wh_day": 4.0, "energy_by_category": "{}",
        "last_energy_log": None}))
    profile = _json.dumps(_json.dumps({
        "gender": "Female", "age": 30, "education": "High school"}))
    with open(HERE / "traces" / "synth_trace_result48.csv", "w",
              newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=[
            "id", "day", "t", "lng", "lat", "parent_id", "action",
            "status", "profile"])
        w.writeheader()
        for i, (d, t) in enumerate([(0, 28801), (0, 29401), (0, 30001),
                                    (1, 1), (1, 601), (1, 1201)]):
            w.writerow({"id": "s1", "day": d, "t": t, "lng": 6.6,
                        "lat": 46.5, "parent_id": "poi_1",
                        "action": "Fall asleep", "status": status,
                        "profile": profile})


def write_households() -> None:
    (HERE / "households").mkdir(exist_ok=True)
    # --- 15-min: 3 households x 96 rows; hh2 misses 8 total_kw cells ----
    cols = (["household_id", "hour", "time", "interval_minutes", "occupancy",
             "sleeping", "refrigerator_kw", "washer_kw", "dryer_kw",
             "shared_washer_kw", "shared_dryer_kw", "electric_stove_kw",
             "oven_kw", "dishwasher_kw", "television_kw",
             "desktop_and_laptop_kw", "total_kw", "Total_number_members"])
    with open(HERE / "households" / "synth_hvac15min.csv", "w",
              newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for hid in ("0", "1", "2"):
            for k in range(96):
                start = k * 900
                occ = 1 if (hid == "0" or k < 24 or k >= 80) else 0
                slp = 1 if (k < 28 or k >= 88) and occ else 0
                apps = {c: 0.02 if c == "refrigerator_kw" else 0.0
                        for c in cols[6:16]}
                if 68 <= k < 72 and hid != "2":
                    apps["washer_kw"] = 0.9
                # total_kw never equals the appliance sum: +0.031 unexplained
                total = ("" if (hid == "2" and 40 <= k < 48)
                         else f"{sum(apps.values()) + 0.031:.6f}")
                w.writerow({
                    "household_id": hid, "hour": start // 3600,
                    "time": f"{start // 3600:02d}:{(start % 3600) // 60:02d}",
                    "interval_minutes": 15, "occupancy": occ,
                    "sleeping": slp, **apps, "total_kw": total,
                    "Total_number_members": 2 + int(hid)})
    # --- household dataset: 16 rows, ids 0..15, incl. bad-data exemplars --
    hh_cols = (["household_id", "gender", "age", "Total_number_members",
                "postal_code", "floor_area_m2", "rooms", "house_type",
                "housing_type", "energy_source_space_heating",
                "space_heating_system", "energy_source_hot_water",
                "Heating_control", "qb_egid", "qb_area_era_m2",
                "qb_source_heating", "qb_system_heating",
                "qb_thermal_specific_capacity_Wh_m2_K",
                "qb_thermal_transmittance_signature_kW_m2_K",
                "qb_power_heating_signature_kW"])
    hh = []
    base = {"postal_code": "1000", "rooms": "3.0",
            "house_type": "Apartment", "housing_type": "Apartment",
            "energy_source_space_heating": "Gas",
            "space_heating_system": "Boiler",
            "energy_source_hot_water": "Gas",
            "Heating_control": "Individual", "qb_egid": "EG1",
            "qb_area_era_m2": "80.0", "qb_source_heating": "Gas",
            "qb_system_heating": "Boiler for single building",
            "qb_thermal_specific_capacity_Wh_m2_K": "110.0",
            "qb_thermal_transmittance_signature_kW_m2_K": "0.0015",
            "qb_power_heating_signature_kW": "8.0"}
    genders = (["Woman", "Man"] * 8)
    for i in range(16):
        r = dict(base)
        r.update(household_id=str(i), gender=genders[i],
                 age=str(30 + i), Total_number_members=str(1 + i % 4),
                 floor_area_m2=str(50 + i))
        hh.append(r)
    # bad-data exemplars (synthetic mirrors of audited real defects)
    hh[3]["qb_thermal_specific_capacity_Wh_m2_K"] = ""          # missing_thermal
    hh[3]["qb_thermal_transmittance_signature_kW_m2_K"] = ""
    hh[3]["qb_power_heating_signature_kW"] = ""
    hh[5]["qb_area_era_m2"] = "0.0"                             # zero_area -> impute
    hh[7]["floor_area_m2"] = ""                                 # missing_floor_area
    hh[9]["qb_source_heating"] = ""
    hh[9]["qb_system_heating"] = "No heat generator"            # no_heat_source
    hh[11]["housing_type"] = "0.0"                              # type_sentinel
    hh[12]["qb_source_heating"] = "Gas/Oil"                     # composite_source
    hh[13]["qb_egid"] = "EG_SH"; hh[14]["qb_egid"] = "EG_SH"    # shared_egid
    with open(HERE / "households" / "synth_household_dataset.csv", "w",
              newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=hh_cols)
        w.writeheader()
        w.writerows(hh)
    # --- survey: 16 rows in file order; sparse ids break id-1 after row 10 -
    sids = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 14, 15, 18, 21, 23]
    with open(HERE / "households" / "synth_survey.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=[
            "id", "gender", "age", "Total_number_members", "postal_code",
            "comfort_winter", "heating_system_set_point"])
        w.writeheader()
        for i in range(16):
            w.writerow({"id": sids[i], "gender": genders[i],
                        "age": 30 + i,
                        "Total_number_members": 1 + i % 4,
                        "postal_code": "1000",
                        "comfort_winter": "Comfortable",
                        "heating_system_set_point": "Sometimes"})
    # --- personas: same file order, ids = survey ids ----------------------
    (HERE / "personas").mkdir(exist_ok=True)
    agents = [{"id": sids[i], "name": f"Synth{i}",
               "gender": "Female" if genders[i] == "Woman" else "Male",
               "age": 30 + i,
               "education": "High school"} for i in range(16)]
    (HERE / "personas" / "synth_agents.json").write_text(
        json.dumps(agents, indent=1))


def write_epw() -> None:
    (HERE / "weather").mkdir(exist_ok=True)
    head = [
        "LOCATION,Synth City,XX,FIC,SRC-SYNTH,000000,46.5,6.6,1.0,400.0",
        "DESIGN CONDITIONS,0",
        "TYPICAL/EXTREME PERIODS,1,Synth,Typical,1/1,12/31",
        "GROUND TEMPERATURES,0",
        "HOLIDAYS/DAYLIGHT SAVINGS,No,0,0,0",
        "COMMENTS 1,synthetic fixture",
        "COMMENTS 2,unit test epw",
        "DATA PERIODS,1,1,Data,Sunday,1/ 1,12/31",
    ]
    flags = "?9?9?9?9E0?9?9?9*9*9?9?9?9*9?9?9*9?9*9*9?9*9"
    rows = []
    # Dec 30-31 from source year 1998, Jan 1-2 from 1999 (TMY stitch)
    for (yr, mo, dy) in [(1998, 12, 30), (1998, 12, 31),
                         (1999, 1, 1), (1999, 1, 2)]:
        for h in range(1, 25):
            db = 2.0 + (mo == 1) * 1.0 + (h % 24) * 0.05
            ghi = 300.0 if 10 <= h <= 15 else 0.0
            fields = [str(yr), str(mo), str(dy), str(h), "0", flags,
                      f"{db:.2f}", "0.00", "80", "94000", "0", "0", "250",
                      f"{ghi:.0f}", "0", "0", "0", "0", "0", "100", "1.5",
                      "7", "7", "777.7", "77777", "9", "999999999", "10",
                      "0.085", "2", "88", "0.1", "0.0", "0.0"]
            rows.append(",".join(fields))
    (HERE / "weather" / "synth_tmy.epw").write_text(
        "\n".join(head + rows) + "\n")


def write_manifest() -> None:
    manifest = {
        "fixture_layer": "synthetic",
        "id_namespace": "synthetic_fixture_v1",
        "generator": "data/fixtures/synthetic/generate.py",
        "contents": {
            "traces/synth_trace_48h.csv": "2 agents x 288 snapshots on the "
                "legacy day/t grid (day reset + cross-midnight)",
            "traces/synth_trace_24h.csv": "distinct second run, same grid, "
                "different actions (multi-run separation)",
            "traces/synth_trace_result48.csv": "result-style columns with "
                "embedded status/profile JSON",
            "households/synth_hvac15min.csv": "3 hh x 96 rows; hh2 has 8 "
                "missing total_kw cells; total_kw never equals appliance sum",
            "households/synth_household_dataset.csv": "16 households incl. "
                "missing_thermal/zero_area/missing_floor_area/no_heat_source/"
                "type_sentinel/composite_source/shared_egid exemplars",
            "households/synth_survey.csv": "16 rows, sparse ids "
                "(id-1 arithmetic fails from row 10)",
            "personas/synth_agents.json": "16 personas, file order = survey",
            "weather/synth_tmy.epw": "Dec30-Jan2, hour 1..24, stitched years "
                "1998/1999",
        },
        "note": "fully fictional; contains no source data",
    }
    (HERE / "manifest.json").write_text(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    write_traces()
    write_households()
    write_epw()
    write_manifest()
    print("synthetic fixtures regenerated under", HERE)
