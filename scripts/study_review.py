#!/usr/bin/env python3
"""Independent trace/metric audit using only the Python standard library.

WSL: python scripts/study_review.py --run-dir /absolute/run --output /audit.json
Reads existing metrics.csv when present; never writes inside the reviewed run.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import defaultdict
from itertools import zip_longest
from pathlib import Path


def _lines(path):
    path = Path(path)
    if not path.exists() and Path(str(path)+".gz").exists():
        path = Path(str(path)+".gz")
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def _positive_linear_area(x, y, hours):
    """Integral of max(0, linear(x,y)): trapezoid or crossing triangle."""
    if min(x, y) >= 0:
        return (x+y)*hours/2
    if max(x, y) <= 0:
        return 0.
    return max(x, y)**2 * hours / (2*abs(y-x))


def _check_close(actual, expected, label, atol=1e-8):
    if not math.isfinite(actual) or not math.isclose(actual, expected, rel_tol=1e-10, abs_tol=atol):
        raise AssertionError(f"{label}: actual={actual!r}, expected={expected!r}")


def audit_run(run_dir):
    """Validate full trace and any window metrics through an independent path."""
    run_dir = Path(run_dir)
    metrics_path = run_dir / "metrics.csv"
    metrics = list(csv.DictReader(metrics_path.open())) if metrics_path.exists() else []
    by_household = defaultdict(list)
    for i, row in enumerate(metrics):
        by_household[row["household_id"]].append((i, int(row["start_s"]), int(row["end_s"])))
    expected = defaultdict(lambda: defaultdict(float))
    endpoints = {}
    totals = defaultdict(lambda: defaultdict(float))
    traces = [_lines(run_dir / "trace" / f"{name}.jsonl") for name in
              ("step_results", "feedback", "observations")]
    previous_end = None
    max_errors = defaultdict(float)
    count = 0
    first_t = None
    for step, feed, obs in zip_longest(*traces):
        assert step is not None and feed is not None and obs is not None, "trace channel lengths"
        a, b, dt = step["elapsed_s"], step["interval_end_s"], step["dt_s"]
        assert dt > 0 and a+dt == b and feed["elapsed_s"] == b and obs["elapsed_s"] == a
        assert previous_end in (None, a), "gap or duplicated interval"
        first_t = a if first_t is None else first_t
        previous_end = b
        people = {p["household_id"]: p for p in obs["persons"]}
        feedback = {p["household_id"]: p for p in feed["persons"]}
        assert len(people) == len(obs["persons"]), "review requires one representative per household"
        for h in step["households"]:
            hid = h["household_id"]
            person, after = people[hid], feedback[hid]
            assert person["person_id"] == after["person_id"]
            p0, p1 = person["comfort_state"], after["comfort_state"]
            endpoints[hid, a], endpoints[hid, b] = p0, p1
            occupied = person["presence"] is not False  # unknown uses evaluator default
            low, high = person["comfort_reference"]["low_C"], person["comfort_reference"]["high_C"]
            t0, t1 = h["temperature_start_C"], h["temperature_end_C"]
            cold = _positive_linear_area(low-t0, low-t1, dt/3600) if occupied else 0.
            hot = _positive_linear_area(t0-high, t1-high, dt/3600) if occupied else 0.
            for key, increment in (("occupied_cold_degree_hours", cold), ("occupied_hot_degree_hours", hot)):
                actual = (p1.get(key) or 0.)-(p0.get(key) or 0.)
                _check_close(actual, increment, f"{hid} {a}:{b} {key}")
                max_errors[key] = max(max_errors[key], abs(actual-increment))
            thermal = h["heating_delivered_W_avg"]*dt/3.6e6
            _check_close(h["thermal_delivered_kWh"], thermal, f"{hid} heat integral")
            residual = abs(h.get("energy_balance_residual_J") or 0.)
            scale = max(abs(h.get("storage_change_J") or 0.), abs(thermal)*3.6e6, 1.)
            assert residual <= scale*1e-6, f"energy residual {hid} {a}"
            values = dict(thermal_kWh=thermal,
                          non_hvac_kWh=h["non_hvac_electricity_kWh"],
                          occupied_h=dt/3600*occupied,
                          capacity_limited_h=dt/3600*h["capacity_limited"],
                          mean_temperature_numerator=(t0+t1)*dt/2,
                          occupied_cold_degree_hours=cold,
                          occupied_hot_degree_hours=hot)
            for carrier, energy in h["hvac_final_energy_kWh"].items():
                assert energy >= 0 and math.isfinite(energy)
                values[f"hvac_{carrier}_kWh"] = energy
            values["hvac_final_kWh"] = sum(h["hvac_final_energy_kWh"].values())
            for key, value in values.items():
                totals[hid][key] += value
            for i, wa, wb in by_household[hid]:
                assert not (a < wa < b or a < wb < b), "window cuts interval"
                if wa <= a < b <= wb:
                    for key, value in values.items():
                        expected[i][key] += value
        count += 1
    for i, row in enumerate(metrics):
        hid, a, b = row["household_id"], int(row["start_s"]), int(row["end_s"])
        calc = dict(expected[i])
        calc["mean_temperature_C"] = calc.pop("mean_temperature_numerator")/(b-a)
        calc["occupied_degree_hours"] = calc["occupied_cold_degree_hours"] + calc["occupied_hot_degree_hours"]
        calc["uncomfortable_occupied_s"] = ((endpoints[hid, b].get("uncomfortable_occupied_s") or 0.)
                                            -(endpoints[hid, a].get("uncomfortable_occupied_s") or 0.))
        for key, value in calc.items():
            if key in row:
                _check_close(float(row[key]), value, f"metric {hid}/{row['window']}/{key}")
    return dict(status="passed", run_dir=str(run_dir), intervals=count,
                start_s=first_t, end_s=previous_end, metric_rows_checked=len(metrics),
                max_comfort_increment_error=dict(max_errors),
                totals={hid: dict(values) for hid, values in totals.items()})


def _sha(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024*1024), b""):
            value.update(block)
    return value.hexdigest()


def audit_matrix(matrix_path, *, verify_raw=True):
    """Check every frozen pair and independently integrate retained raw runs."""
    matrix_path = Path(matrix_path)
    matrix = json.loads(matrix_path.read_text())
    for path, expected in matrix["input_hashes"].items():
        assert _sha(path) == expected, f"input digest changed: {path}"
    snapshot = matrix_path.parent / "source_snapshot"
    for path, expected in matrix["source_hashes"].items():
        assert _sha(snapshot/path) == expected, f"source snapshot digest changed: {path}"
    records, raw_audits, counts = [], {}, defaultdict(int)
    carriers = ("electricity", "gas", "oil", "district", "biomass", "other", "unknown")
    additive = ("thermal_kWh", "hvac_final_kWh", "non_hvac_kWh",
                *[f"hvac_{c}_kWh" for c in carriers],
                "occupied_cold_degree_hours", "occupied_hot_degree_hours",
                "occupied_degree_hours", "uncomfortable_occupied_s", "capacity_limited_h")
    for task in matrix["tasks"]:
        body = {k: v for k, v in task.items() if k != "task_sha256"}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        assert digest == task["task_sha256"], f"task fingerprint {task['task_id']}"
        for arm in ("no_dr", "with_dr"):
            assert _sha(task[arm+"_config"]) == task[arm+"_sha256"]
        pair = json.loads((Path(task["output_dir"])/"pair_result.json").read_text())
        assert pair["status"] == "completed", f"incomplete task {task['task_id']}"
        assert pair["task_sha256"] == task["task_sha256"]
        attempt = Path(pair["attempt_dir"])
        assert _sha(attempt/"warmup/checkpoint.json") == pair["shared_checkpoint_sha256"]
        if task.get("shared_warmup"):
            assert pair["shared_checkpoint_sha256"] == task["shared_warmup"]["sha256"]
            assert _sha(task["shared_warmup"]["config"]) == task["shared_warmup"]["config_sha256"]
        rows = list(csv.DictReader(Path(pair["pair_metrics"]).open()))
        expected_ids = {(str(h), w) for h in task["household_ids"] for w in task["windows"]}
        assert {(r["household_id"], r["window"]) for r in rows} == expected_ids
        assert len(rows) == len(expected_ids), "duplicate pair metric row"
        indexed = {(r["household_id"], r["window"]): r for r in rows}
        for row in rows:
            hid, window = row["household_id"], row["window"]
            for key in additive:
                no, dr, delta = (float(row[a+"_"+key]) for a in ("no_dr", "dr", "delta"))
                assert no >= -1e-9 and dr >= -1e-9, f"negative absolute {hid}/{key}"
                _check_close(delta, dr-no, f"pair {hid}/{window}/{key}")
                if window == "pre_event" or task["mode"] == "wcc_fixed_terminal":
                    _check_close(delta, 0., f"invariant {hid}/{window}/{key}")
            _check_close(float(row["delta_non_hvac_kWh"]), 0., "exogenous load")
            for arm in ("no_dr", "dr"):
                final = sum(float(row[f"{arm}_hvac_{c}_kWh"]) for c in carriers)
                _check_close(float(row[arm+"_hvac_final_kWh"]), final, "carrier closure")
            if window == "evaluation":
                accepted, declined, withdrawn = (float(row[k]) for k in ("dr_accepted", "dr_declined", "dr_withdrawn"))
                assert 0 <= accepted <= 1 and 0 <= declined <= 1 and accepted+declined <= 1
                assert 0 <= withdrawn <= accepted
                if task["mode"] == "wcc_fixed_terminal":
                    assert float(row["dr_apply_executed"]) == 0
                for key in additive:
                    for arm in ("no_dr", "dr", "delta"):
                        sub = sum(float(indexed[hid, w][arm+"_"+key]) for w in ("pre_event", "event", "recovery"))
                        _check_close(float(row[arm+"_"+key]), sub, f"window sum {hid}/{arm}/{key}")
            records.append(row)
        for arm in ("no_dr", "with_dr"):
            run = attempt/arm
            status = json.loads((run/"status.json").read_text())
            assert status["status"] == "completed" and status["first_failure"] is None
            assert status["energy_balance_violations"] == 0
            if verify_raw and any((run/"trace").glob("step_results.jsonl*")):
                raw_audits[task["task_id"]+"/"+arm] = audit_run(run)
        counts[task["mode"]] += 1
    return dict(status="passed", matrix=str(matrix_path), tasks_checked=len(matrix["tasks"]),
                pair_metric_rows_checked=len(records), tasks_by_mode=dict(counts),
                retained_raw_runs_checked=len(raw_audits), raw_audits=raw_audits,
                raw_review_performed=verify_raw,
                initialization=dict(warmup_days=matrix["warmup_days"],
                    warmup_decision_check_s=matrix.get("warmup_decision_check_s", matrix["decision_check_s"]),
                    evaluation_decision_check_s=matrix["decision_check_s"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run-dir", type=Path)
    source.add_argument("--matrix", type=Path)
    parser.add_argument("--metrics-only", action="store_true",
                        help="matrix checks only; use after raw runs already have separate audit evidence")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = audit_matrix(args.matrix, verify_raw=not args.metrics_only) if args.matrix else audit_run(args.run_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2)+"\n")
    keys = ("status", "tasks_checked", "pair_metric_rows_checked", "retained_raw_runs_checked") if args.matrix else ("status", "intervals", "metric_rows_checked")
    print(json.dumps({k: result[k] for k in keys}))


if __name__ == "__main__":
    main()
