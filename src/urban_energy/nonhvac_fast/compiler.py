"""The only boundary with the fitted Python 3.11 model stack."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
SIMULATOR = ROOT / "household_energy_simulator"
PYTHON = ROOT / "outputs/appliance_match_review_2026-11-25/test-env/bin/python"
ACTIVITIES = ("cooking", "laundry", "dishwashing", "entertainment", "work", "sleeping")
THREADS = dict(OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")


def load_bundle(directory):
    path = Path(directory)
    manifest = json.loads((path / "manifest.json").read_text())
    if manifest["version"] != 1 or tuple(manifest["activities"]) != ACTIVITIES:
        raise ValueError("Incompatible population bundle")
    with np.load(path / "population.npz", allow_pickle=False) as archive:
        return dict(archive)


def compile_population(roster, destination, *, seed=42, survey=None, buildings=None,
                       simulator_root=SIMULATOR, python=PYTHON):
    """Compile a CSV, DataFrame or iterable of records. Survey rows join by household_id."""
    from tempfile import TemporaryDirectory
    import csv

    with TemporaryDirectory() as tmp:
        def materialize(value, name):
            if value is None or isinstance(value, (Path, str)):
                return str(value) if value is not None else None
            path = Path(tmp) / name
            if hasattr(value, "to_csv"):
                if value.index.name in ("household_id", "DwellingID"):
                    value = value.reset_index()
                value.to_csv(path, index=False)
            else:
                rows = iter(value)
                first = next(rows)
                with path.open("w", newline="") as file:
                    writer = csv.DictWriter(file, fieldnames=list(first))
                    writer.writeheader()
                    writer.writerow(first)
                    writer.writerows(rows)
            return str(path)

        options = dict(roster=materialize(roster, "input.csv"), destination=str(destination),
                       survey=materialize(survey, "survey.csv"), buildings=materialize(buildings, "buildings.csv"),
                       seed=seed, simulator_root=str(simulator_root))
        if Path(sys.prefix).resolve() == Path(python).parent.parent.resolve():
            _compile(**options)
        else:
            env = dict(os.environ, **THREADS, PYTHONDONTWRITEBYTECODE="1", MPLCONFIGDIR=tmp)
            subprocess.run([str(python), "-B", __file__, json.dumps(options)], check=True, env=env)
    return load_bundle(destination)


def _transitions(models, frame, pd):
    names = list(dict.fromkeys(c for model in models.values() for c in model.features
                               if c not in ("hour", "state_t")))
    native = frame.reindex(columns=names)
    both = pd.concat((native, native.assign(gmm_labels=0)), ignore_index=True)
    keys, unique = pd.factorize(pd.MultiIndex.from_frame(both), sort=False)
    static = both.loc[~both.duplicated()]
    if len(unique) != len(static):
        raise ValueError("Inconsistent feature grouping")
    grid = static.iloc[np.repeat(np.arange(len(static)), 48)].reset_index(drop=True)
    grid["state_t"] = np.tile([0, 1], len(grid)//2)
    grid["hour"] = np.tile(np.repeat(np.arange(24), 2), len(static))
    tables = []
    for name in ACTIVITIES:
        model = models[name]
        if not np.array_equal(model.hours, np.arange(24)):
            raise ValueError("Expected 24 civil hours")
        x = grid[model.features].copy()
        for col in model.categorical:
            x[col] = x[col].astype(str).replace("nan", "Unknown")
        tables.append(model.model.predict_proba(x, thread_count=1)[:, 1].reshape(-1, 24, 2))
    return keys.reshape(2, -1).T, np.stack(tables, axis=1)


def _compile(roster, destination, survey, buildings, seed, simulator_root):
    started = perf_counter()
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(simulator_root), str(ROOT / "scripts")]
    import pandas as pd
    from household_simulator.inputs import load_households
    from household_simulator.models import load_models
    from household_simulator import dr_predict
    from household_simulator.engine.appliance_simulation import _is_retired_or_nonworking
    from prepare_joint_appliances import stock_and_habits, observed_response, DEVICES

    models = load_models()
    original, frame = load_households(roster, models, buildings_path=buildings)
    ids = original.household_id.to_numpy(str)
    n = len(ids)
    out = dict(ids=ids, members=frame.Total_number_members.to_numpy(int),
               rooms=frame.rooms.to_numpy(float), house=frame.housing_type.eq("House").to_numpy(),
               nonworking=frame.Occupation_category.map(
                   lambda x: _is_retired_or_nonworking({"Occupation_category": x})).to_numpy())
    for col, key, default in (("BuildingEGID", "building", ""), ("w_h", "weight", 1.)):
        out[key] = original.get(col, pd.Series(default, index=frame.index)).to_numpy(type(default))

    out["mfh"] = (original["dwelling_class"].str.startswith("MFH").to_numpy(bool)
                  if "dwelling_class" in original else ~out["house"])
    frame["gmm_labels"] = out["native_cluster"] = models["gmm_pipe"].predict(frame).astype(int)
    clusters = models["cluster_hourly_models"]
    if sorted(clusters) != list(range(len(clusters))):
        raise ValueError("Expected contiguous zero-based cluster labels")
    out["p0"] = np.array([models["p0_dict"].get(i, .5) for i in range(len(clusters))])
    out["P_hourly"] = np.stack([clusters[i]["P_hourly"] for i in range(len(clusters))])
    # Neither simulate_days nor the regional wrapper supplies cluster_hour_profiles.
    out["hour_weights"] = np.full((len(clusters), len(ACTIVITIES), 24), 1/24)
    # The first 24 draws are the occupancy chain. Usage has an independent
    # generator initialized with the same seed as stock in the fitted pipeline.
    draws = np.empty((n, 26 + len(models["stock_models"])))
    for i, hid in enumerate(ids):
        key = hashlib.sha256(f"{seed}|{hid}|stock|".encode()).digest()
        draws[i] = np.random.default_rng(int.from_bytes(key[:8], "big")).random(draws.shape[1])

    def sample(name, model, features, u, size=None):
        if model is None:
            frame[name] = 0
            return
        raw = model.predict_proba(frame[features])
        labels = model.named_steps["clf"].classes_
        if size:
            prob = np.zeros((n, size))
            for j, label in enumerate(labels):
                if 0 <= int(label) < size:
                    prob[:, int(label)] = raw[:, j]
            prob[prob.sum(axis=1) == 0, 0] = 1
            labels = np.arange(size)
        else:
            prob = raw
            out["classes_" + name] = np.asarray(labels, str)
        prob = prob / prob.sum(axis=1, keepdims=True)
        out["prob_" + name] = prob
        cdf = prob.cumsum(axis=1)
        frame[name] = labels[(u[:, None] >= cdf/cdf[:, -1:]).sum(axis=1)]

    sample("washer_dryer_shared", models["washer_dryer_shared_model"],
           models["washer_dryer_shared_features"], draws[:, 24])
    stock = models["stock_models"]
    usage = models["usage_models"]
    for kind, group, start, size in (("stock", stock, 25, 3), ("usage", usage, 0, 5)):
        cursor = start
        for name, pipeline in group.items():
            sample(name, pipeline, models[kind + "_features"], draws[:, cursor], size)
            cursor += pipeline is not None
        if kind == "stock":
            fixed_index = cursor
    sample("fixed_time_use_washer_dryer", models["fixed_time_washer_dryer_model"],
           models["fixed_time_washer_dryer_features"], draws[:, fixed_index])
    observed = {}
    if survey:
        data = pd.read_csv(survey, dtype=str).rename(columns={"DwellingID": "household_id"})
        observed = data.set_index("household_id", verify_integrity=True).fillna("").to_dict("index")
        for i, hid in enumerate(ids):
            if hid in observed:
                fixed, _ = stock_and_habits(frame.loc[i], _survey_fields(observed[hid]), stock, usage)
                frame.loc[i] = fixed.reindex(frame.columns)
    for col in (*stock, *usage):
        out[col] = frame[col].to_numpy(int)
    for col in ("washer_dryer_shared", "fixed_time_use_washer_dryer"):
        out[col] = frame[col].eq("Yes").to_numpy()
    for name in DEVICES:
        frame[name + "_usage_level"] = frame[name + "_usage"]
    # Expose all seven fitted class distributions as well as the wrapper's
    # derived participation, shift and delay probabilities.
    dr_dir = Path(simulator_root) / "models" / "dr"
    predictions = {}
    for path in sorted(dr_dir.glob("*.json")):
        target = path.stem
        artifact = dr_predict.load_artifact(dr_dir, target)
        pred = dr_predict.predict_artifact(frame, artifact)
        predictions[target] = pred
        out["dr_" + target] = pred.to_numpy()
        out["classes_dr_" + target] = np.asarray(pred.columns, str)
    overall = predictions["overall_dr_willingness_3class"]
    response = pd.DataFrame({"overall_participation_probability":
                             overall["Very likely"] + .5 * overall["Somewhat likely"]})
    for name in DEVICES:
        op = predictions[name + "_operation_willingness_3class"]
        response[name + "_operation_shift_probability"] = op["Always"] + .5 * op["Sometimes"]
        delay = predictions[name + "_delay_duration_ordinal"]
        for key, label in zip(("less_1h", "few_hours", "one_day"),
                              ("less than 1 hour", "Few hours (eg 3-4 hours)", "One day or more")):
            response[f"{name}_delay_{key}_probability"] = delay[label]
    deadlines = np.full((n, 3), -1)  # No stated delay, including survey routing skips.
    if observed:
        for i, hid in enumerate(ids):
            if hid in observed:
                probabilities, limits, sources = observed_response(response.loc[i], _survey_fields(observed[hid]))
                response.loc[i] = probabilities
                deadlines[i] = [limits[d] if sources[d + "_delay"] == "survey" else -1 for d in DEVICES]
    out.update(deadlines=deadlines, response=response.to_numpy(), response_names=np.asarray(response.columns, str))
    scored = perf_counter()
    out["tuple_index"], out["transition"] = _transitions(models["ctvmm_models"], frame, pd)
    finished = perf_counter()
    folder = Path(destination)
    folder.mkdir(parents=True, exist_ok=True)
    np.savez(folder / "population.npz", **out)
    manifest = dict(version=1, households=n, seed=seed, activities=ACTIVITIES,
                    native_tuples=len(np.unique(out["tuple_index"][:, 0])),
                    total_tuples=len(out["transition"]), hour_weights="uniform (fitted wrapper default)",
                    model_manifest_sha256=hashlib.sha256(
                        (Path(simulator_root) / "model_manifest.json").read_bytes()).hexdigest())
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2)+"\n")
    print(f"Compiled {n} households in {perf_counter()-started:.3f}s "
          f"(CatBoost {finished-scored:.3f}s)", flush=True)


def _survey_fields(values):
    from collections import defaultdict
    return defaultdict(str, values)


if __name__ == "__main__":
    _compile(**json.loads(sys.argv[1]))
