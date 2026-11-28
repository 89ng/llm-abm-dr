"""Audit paired weekly thermal replays, policy permissions and target forecast fit."""
from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from run_week_thermal import ARMS, CHANNELS, COMFORT_CHANNELS, DAY, END, HORIZON, PRE


def check_case(directory):
    complete = json.loads((directory / "complete.json").read_text())
    for filename, digest in complete["input_sha256"].items():
        assert sha256(Path(filename).read_bytes()).hexdigest() == digest
    profiles = json.loads((directory / "households.json").read_text())
    metadata = next(iter(profiles.values()))
    season, replicate = directory.parent.name, directory.name
    replay_path, = [path for path in complete["input_sha256"] if Path(path).name == "baseline.npz"]
    with np.load(replay_path, allow_pickle=False) as replay:
        raw_values = replay["values"]
        raw_hids = replay["household_id"].tolist()
        raw_stamps = replay["timestamps"].tolist()
        assert replay["channels"].tolist() == [
            "private_meter_w", "outside_meter_w", "private_gain_w", "outside_gain_w",
            "occupancy", "sleeping",
        ]
    report = []
    for arm in ARMS:
        with np.load(directory / f"{arm}.npz", allow_pickle=False) as bundle:
            hids = bundle["household_id"].tolist()
            stamps = bundle["timestamps"].tolist()
            values = bundle["values"]
            five = bundle["comfort5m_values"]
            weather = bundle["weather_outdoor_c"]
            assert bundle["channels"].tolist() == list(CHANNELS)
            assert bundle["comfort5m_channels"].tolist() == list(COMFORT_CHANNELS)
        if arm == "baseline":
            base, base_stamps, base_hids = values, stamps, hids
            base_weather = weather
            raw = raw_values[[raw_hids.index(hid) for hid in hids]]
            assert stamps == raw_stamps
            assert np.array_equal(values[:, :, :4], raw[:, :, :4] / 4000)
            assert np.array_equal(values[:, :, 9], raw[:, :, 4] / 4)
        assert (hids, stamps) == (base_hids, base_stamps)
        assert np.array_equal(weather, base_weather)
        assert values.shape == (16, HORIZON, len(CHANNELS))
        assert five.shape == (16, (HORIZON - PRE) * 3, len(COMFORT_CHANNELS))
        assert np.array_equal(values[:, :PRE], base[:, :PRE], equal_nan=True)
        assert np.array_equal(values[:, :, 9], base[:, :, 9])
        assert np.array_equal(values[:, :, (1, 3)], base[:, :, (1, 3)])
        assert np.allclose(values[:, :-1, 7], values[:, 1:, 6], atol=1e-10)
        assert np.allclose(five[:, :-1, 1], five[:, 1:, 0], atol=1e-10)
        assert np.allclose(five[:, :, 2:5].reshape(16, HORIZON - PRE, 3, 3).sum(axis=2),
                           values[:, PRE:, 9:12], atol=1e-10)
        assert np.allclose(values[:, :, :4].sum(axis=1), base[:, :, :4].sum(axis=1), atol=1e-10)
        dispatch = json.loads((directory / f"{arm}_dispatch.json").read_text())
        assert len(dispatch["parts"]) == len(dispatch["scheduled"])
        starts = {p["person_id"]: p for p in metadata.values()}
        if arm in {"baseline", "solar_voluntary", "solar_target"}:
            assert not dispatch["scheduled"]
        for offer in dispatch["scheduled"]:
            person, eid = offer["person_id"], offer["event_id"]
            hid = starts[person]["household_id"]
            eligible = profiles[eid][hid]
            assert eligible["voluntary_invitation_eligible"]
            if arm.endswith("_target"):
                assert 0 < offer["offered_delta_K"] <= eligible["consent_cap_K"]
            part = dispatch["parts"][f"{person}|{eid}"]
            assert part["status"] in {"expired", "declined", "withdrawn"}
            assert not str(part.get("restore_state")).startswith("failed")
        index_by_time = {stamp: slot for slot, stamp in enumerate(stamps)}
        service_indices = {stamps[k][:10]: k for k in range(PRE, END, DAY)}
        for i, hid in enumerate(hids):
            known = metadata[hid]["hvac_electric_known"]
            activity = [offer["start_s"] // 900 for offer in dispatch["scheduled"]
                        if offer["person_id"] == metadata[hid]["person_id"]]
            moves = dispatch["decisions"].get(hid, {}).get("wet_moves", ())
            for move in moves:
                if move["window"] == "solar":
                    planned = move.get("planning_day", move["day"])
                    service = move.get("service_day", move["day"])
                    assert service_indices[service] - service_indices[planned] in {0, DAY}
                for cycle in move["cycles"]:
                    activity.extend(index_by_time[cycle[field]]
                                    for field in ("baseline_start", "shifted_start"))
            first_action = min(activity, default=HORIZON)
            assert np.array_equal(values[i, :first_action], base[i, :first_action], equal_nan=True)
            assert bool(np.isfinite(values[i, :, 5]).all()) == known
            if not known:
                assert np.isnan(values[i, :, 5]).all()
                assert not any(m["window"] == "solar" for m in moves)
            for first in range(PRE, END, DAY):
                day = stamps[first][:10]
                event = slice(first + 68, first + 88)
                gross_ref = float(base[i, event, :][:, [0, 5]].sum()) if known else None
                gross = float(values[i, event, :][:, [0, 5]].sum()) if known else None
                plan = dispatch["decisions"].get(hid, {}).get(day)
                forecast = None
                count = 0
                cap = None
                if plan:
                    assert np.isclose(plan["starting_temperature_c"], values[i, first, 6], atol=1e-10)
                    candidates = dict(plan["heat_menu_gross_reduction_kwh"])
                    forecast = candidates[plan["chosen_setback_k"]]
                    count = len(candidates)
                    cap = max(candidates)
                reduction = gross_ref - gross if known else None
                error = reduction - forecast if forecast is not None else None
                report.append(dict(season=season, replicate=replicate, arm=arm, household_id=hid,
                                   date=day, known_gross=known, gross_ref_kwh=gross_ref, gross_kwh=gross,
                                   reduction_kwh=reduction, forecast_reduction_kwh=forecast,
                                   delivered_minus_forecast_kwh=error, menu_options=count,
                                   max_menu_K=cap, quota_hit=(reduction >= .1 * gross_ref - 1e-9)
                                   if known else None))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    cases = sorted(args.root.glob("*/*/complete.json"))
    if not args.partial:
        assert len(cases) == 20
    results = [record for case in cases for record in check_case(case.parent)]
    if not results:
        raise ValueError("No completed weekly cases available.")
    with (args.root / "verification.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=results[0])
        writer.writeheader()
        writer.writerows(results)
    print(f"Audited {len(cases)} paired input sets and {len(results)} arm × household × day observations.")


if __name__ == "__main__":
    main()
