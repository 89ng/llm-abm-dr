"""Audit the wet scheduler on the paired cohorts and the washer readiness sensitivity."""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

import numpy as np

from weeks_wet import WATT_TO_KWH, WetSchedule


def rows(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def check(root, replication_count, include_metered_hvac=False, fully_known_only=False, thermal_root=None):
    summary = []
    for season in ("winter", "spring"):
        solar = rows(root / "solar" / f"{season}.csv")
        pv = np.array([float(row["pv_w"]) * WATT_TO_KWH for row in solar])
        for rep in range(replication_count):
            source = root / "appliance" / season / f"r{rep:03}"
            with np.load(source / "baseline.npz") as store:
                baseline = {key: store[key] for key in ("timestamps", "household_id", "values", "wet_w")}
            if list(baseline["timestamps"]) != [row["timestamp"] for row in solar]:
                raise ValueError("PV and wet replay civil grids differ.")
            hids = [str(hid) for hid in baseline["household_id"]]
            heat = np.zeros(baseline["values"].shape[:2])
            if include_metered_hvac:
                thermal = (thermal_root or root / "thermal") / season / f"r{rep:03}" / "baseline.npz"
                with np.load(thermal) as store:
                    assert store["timestamps"].tolist() == baseline["timestamps"].tolist()
                    by_id = store["household_id"].tolist()
                    channel = store["channels"].tolist().index("hvac_kwh_e")
                    heat = store["values"][[by_id.index(hid) for hid in hids], :, channel]
            metadata = json.loads((source / "household_metadata.json").read_text())
            cycles = defaultdict(list)
            for cycle in rows(source / "cycles.csv"):
                cycles[cycle["household_id"]].append(cycle)
            days = [str(stamp)[:10] for stamp in baseline["timestamps"][1344:2016:96]]
            for i, household in enumerate(baseline["household_id"]):
                info = metadata[str(household)]
                values = baseline["values"][i]
                wet_w = baseline["wet_w"][i]
                if fully_known_only and not np.isfinite(heat[i]).all():
                    continue
                measured_heat = np.nan_to_num(heat[i])
                if not include_metered_hvac:
                    scope = "known_private_non_hvac_loads"
                elif np.isfinite(heat[i]).all():
                    scope = "private_meter_with_accountable_hvac"
                else:
                    scope = "known_private_loads_including_accountable_hvac_intervals"
                initial = values[:, 0] * WATT_TO_KWH + measured_heat
                for advance in (True, False):
                    for regime in ("solar_voluntary", "solar_target", "joint_voluntary"):
                        schedule = WetSchedule(baseline["timestamps"], values, wet_w, cycles[str(household)],
                                               info["fixed_laundry"], info["probabilities"], info["deadlines"],
                                               pv, (season, f"r{rep:03}", str(household)),
                                               allow_washer_advance=advance, solar_service_days=days)
                        for day in days:
                            expected = schedule.values[:, 0] * WATT_TO_KWH + measured_heat
                            if regime == "solar_target":
                                schedule.conditional_solar(day, expected)
                            elif regime == "solar_voluntary":
                                schedule.voluntary_solar(day, expected)
                            else:
                                schedule.voluntary(day, "joint", expected)
                        final = schedule.values[:, 0] * WATT_TO_KWH + measured_heat
                        gain = float((np.minimum(final, pv) - np.minimum(initial, pv)).sum())
                        analytic_gain = sum(action["incremental_pv_self_consumption_kwh"] for action in schedule.ledger)
                        assert np.allclose(wet_w.sum(axis=0), schedule.wet.sum(axis=0), rtol=0, atol=1e-7)
                        assert np.allclose(wet_w[:, 3:], schedule.wet[:, 3:], rtol=0, atol=0)
                        assert np.isclose(gain, analytic_gain, rtol=0, atol=1e-9)
                        assert np.all(schedule.wet >= -1e-9)
                        assert np.all(schedule.values[:, :4] >= -1e-6)
                        assert np.isclose(initial.sum(), final.sum(), rtol=0, atol=1e-9)
                        moved = [cycle["cycle_id"] for action in schedule.ledger for cycle in action["cycles"]]
                        assert len(set(moved)) == len(moved)
                        assert all(schedule.awake[schedule.index[cycle["shifted_start"][:16]]]
                                   for action in schedule.ledger for cycle in action["cycles"])
                        for action in schedule.ledger:
                            if action["window"] == "solar":
                                assert action["incremental_pv_self_consumption_kwh"] > 0
                                assert action["added_kwh_from_preexisting_export_in_solar_window"] > 0
                                assert action["service_day"] in days
                                assert action["service_day"] >= action["planning_day"]
                                assert all(c["baseline_start"][:10] >= action["planning_day"]
                                           for c in action["cycles"])
                        advances = sum(action["completion_advance_minutes"] > 0 for action in schedule.ledger)
                        assert advance or advances == 0
                        summary.append({"season": season, "replicate": rep, "household_id": household,
                                        "regime": regime, "washer_advance_allowed": advance,
                                        "electricity_scope": scope,
                                        "moves": len(schedule.ledger), "advances": advances,
                                        "overnight_solar_moves": sum(action["service_day"] > action["planning_day"]
                                            for action in schedule.ledger if action["window"] == "solar"),
                                        "cycles": len(moved), "whole_cycle_kwh": sum(
                                            action["original_cycle_kwh"] for action in schedule.ledger),
                                        "incremental_pv_self_use_kwh": gain})
            print(f"{season} r{rep:03}: energy, PV, service, access and repeat-move checks passed", flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--replications", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--include-metered-hvac", action="store_true")
    parser.add_argument("--fully-known-only", action="store_true")
    parser.add_argument("--thermal-root", type=Path)
    args = parser.parse_args()
    if args.fully_known_only and not args.include_metered_hvac:
        parser.error("--fully-known-only requires --include-metered-hvac")
    summary = check(args.root, args.replications, args.include_metered_hvac,
                    args.fully_known_only, args.thermal_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)


if __name__ == "__main__":
    main()
