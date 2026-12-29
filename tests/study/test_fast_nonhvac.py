"""End-to-end tests with the frozen Python 3.11 simulator as an external oracle."""
import csv
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from urban_energy.nonhvac_fast import (
    ApplianceParameters, assemble_days, compile_population, load_bundle, simulate, to_regional_profile_pool,
)
from urban_energy.nonhvac_fast.behavior import hourly
from urban_energy.nonhvac_fast.cli import extract_sample
from urban_energy.nonhvac_fast.compiler import PYTHON, ROOT, SIMULATOR, THREADS
from urban_energy.nonhvac_fast.render import Home, base
from urban_energy.study import regional_480 as regional


@pytest.fixture(scope="module")
def population(tmp_path_factory):
    directory = tmp_path_factory.mktemp("fast")
    extract_sample(directory/"sample.csv")
    with (directory/"sample.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len({r["DwellingID"] for r in rows}) == 1837
    # Fixed selection spanning all clusters, housing types and both laundry meters.
    with (directory/"roster.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows[i] for i in (0, 645, 258, 903, 1419, 1677, 7, 13))
    compile_population(directory/"roster.csv", directory)
    return directory


def oracle(directory, mode):
    env = dict(os.environ, **THREADS, MPLCONFIGDIR=str(directory), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, (ROOT/"src", ROOT/"scripts", SIMULATOR))))
    subprocess.run([str(PYTHON), "-B", str(Path(__file__).with_name("_fast_oracle.py")),
                    str(directory), mode], env=env, check=True)


def test_model_inference_and_exact_render_assembly(population):
    manifest = json.loads((population/"manifest.json").read_text())
    assert manifest["model_manifest_sha256"] == hashlib.sha256((SIMULATOR/"model_manifest.json").read_bytes()).hexdigest()
    b = load_bundle(population)
    assert b["transition"].shape == (manifest["total_tuples"], 6, 24, 2)
    assert set(b["native_cluster"]) == {0, 1, 2}
    assert all(not a.dtype.hasobject for a in b.values())
    oracle(population, "inference")


def test_observed_overrides_and_repeatability(population, tmp_path):
    b = load_bundle(population)
    hid = b["ids"][0]
    survey = [dict(household_id=hid, washer_count="0", washer_usage="Daily", dryer_count="More than 2",
                   washer_dryer_shared="Yes", fixed_time_use_washer_dryer="No",
                   willingness_DR="Very likely", washer_delay_time="less than 1 hour")]
    changed = compile_population(population/"roster.csv", tmp_path, survey=survey)
    assert changed["washer_count"][0] == 1 and changed["washer_usage"][0] == 4
    assert changed["dryer_count"][0] == 3 and changed["washer_dryer_shared"][0]
    assert not changed["fixed_time_use_washer_dryer"][0]
    assert changed["deadlines"][0, 1] == 45
    assert changed["response"][0, 0] == 1
    for k in ("washer_count", "response", "prob_fixed_time_use_washer_dryer"):
        np.testing.assert_array_equal(b[k][1:], changed[k][1:])
    np.testing.assert_array_equal(b["transition"], changed["transition"])


def test_raw_activity_state_survives_absence(population):
    b = load_bundle(population)
    b["p0"][:] = 0
    b["P_hourly"][:, :, :, 0] = 0
    b["transition"][:] = 0
    b["transition"][:, :, 0, 0] = 1
    b["transition"][:, :, 1:, 1] = 1
    home, activity, _ = hourly(b, np.arange(3), np.array([True, False]), 42, "2050-01-01")
    assert not home[..., 0].any() and not activity[..., 0].any()
    assert activity[..., 1:].all()


def test_cross_day_precedence_and_boundary():
    p = ApplianceParameters.default().with_overrides({"DRYER_TRANSFER_DELAY_MINUTES": 30})
    history = np.zeros((192, 3))
    history[:, 0] = 100
    history[[94, 101, 103, 106, 191], 1] = 1
    history[101, 2] = 1
    jobs = [[(1, 94, np.full(7, 300.)), (2, 96, np.full(6, 700.)),
             (3, 94, np.full(8, 400.)), (4, 95, np.full(4, 800.))],
            [(0, 95, np.full(3, 450.)), (1, 96, np.full(5, 200.)), (2, 96, np.ones(4))]]
    daily = [(history[d*96:(d+1)*96], np.zeros((96, 5)), jobs[d]) for d in range(2)]
    times = [datetime(2050, 1, 1)+timedelta(minutes=15*i) for i in range(193)]
    values, wet, rows, boundary = assemble_days("test", times, daily, p)
    assert [r["start"] for r in rows] == [94, 103, 94, 106, 191]
    assert rows[1]["predecessor_cycle_id"] == 0 and rows[3]["predecessor_cycle_id"] == 2
    assert rows[0]["cross_midnight_tail_restored"] and rows[-1]["touches_day_boundary"]
    assert len(boundary) == 2 and boundary[1]["earliest_possible_start"] == 199
    assert boundary[1]["predecessor_cycle_id"] == boundary[0]["cycle_id"]
    np.testing.assert_allclose(wet.sum()/4000, sum(r["kwh"] for r in rows), rtol=0, atol=1e-12)
    np.testing.assert_array_equal(values[:, 0], 100+wet[:, :3].sum(axis=1))
    np.testing.assert_array_equal(values[:, 1], wet[:, 3:].sum(axis=1))
    np.testing.assert_array_equal(values[:, 2], 90+.5*wet[:, :3].sum(axis=1))


def test_weekday_override_and_weekend_correction(population):
    b = load_bundle(population)
    days = 70
    wd = (np.arange(days)+5) % 7 < 5
    _, _, clusters = hourly(b, np.arange(8), wd, 42, "2050-01-01", 0)
    assert not clusters[:, wd].any()
    assert np.all(clusters[:, ~wd] == b["native_cluster"][:, None])
    baseline = simulate(b, n_days=days)
    wfh = simulate(b, n_days=days, weekday_cluster_override=0)
    weekend = simulate(b, n_days=days, weekend_daytime_correction=True)
    def daytime(run):
        return run.occupancy.reshape(8, days, 96)[:, :, 36:68]
    assert daytime(wfh)[:, wd].mean() > daytime(baseline)[:, wd].mean()+.1
    assert daytime(weekend)[:, ~wd].mean() > daytime(baseline)[:, ~wd].mean()+.05
    for name in "occupancy", "sleeping":
        original = getattr(baseline, name).reshape(8, days, 96)
        np.testing.assert_array_equal(original[:, ~wd], getattr(wfh, name).reshape(8, days, 96)[:, ~wd])
        np.testing.assert_array_equal(original[:, wd], getattr(weekend, name).reshape(8, days, 96)[:, wd])


def test_equipment_sync_json_and_scaling(population, tmp_path):
    p = ApplianceParameters.default()
    assert p == ApplianceParameters.from_simulator_package(SIMULATOR)
    p.to_json(tmp_path/"params.json")
    assert p == ApplianceParameters.from_json(tmp_path/"params.json")
    for bad in ({"bad": 1}, {"base_sensible_fraction": 1.2}, {"OVEN_LONG_EVENT_PROBABILITY": -1},
                {"TV_DAILY_SESSION_RANGE": [2, 1]}, {"LIGHTING_LOCATION_LATITUDE_DEG": float("nan")}):
        with pytest.raises(ValueError):
            p.with_overrides(bad)
    override = dict(WET_APPLIANCE_PROGRAM_MIX={"washer": [
        dict(x, energy=[2*v for v in x["energy"]]) for x in p.WET_APPLIANCE_PROGRAM_MIX["washer"]]},
        DISHWASHER_EVENT_ENERGY_RANGE_KWH={k: [2*v for v in r] for k, r in p.DISHWASHER_EVENT_ENERGY_RANGE_KWH.items()},
        APARTMENT_BASE_LOAD_BY_MEMBERS_KW={k: {q: 2*v[q] for q in ("q1", "median", "q3")}
                                           for k, v in p.APARTMENT_BASE_LOAD_BY_MEMBERS_KW.items()})
    (tmp_path/"delta.json").write_text(json.dumps(override))
    changed = ApplianceParameters.from_json(tmp_path/"delta.json")
    room = Home(2, 3., False, 0, 0, 0, 1)
    np.testing.assert_allclose(base(room, np.random.default_rng(3), changed, 8),
                               2*base(room, np.random.default_rng(3), p, 8), atol=1e-12, rtol=0)
    a, b = (simulate(population, params=params, n_days=30) for params in (p, changed))
    np.testing.assert_array_equal(a.occupancy, b.occupancy)
    np.testing.assert_array_equal(a.sleeping, b.sleeping)
    assert a.wet_w[:, :, [0, 1, 3]].sum(axis=(0, 1)).min() > 0
    np.testing.assert_array_equal(a.wet_w*[2, 2, 1, 2, 1], b.wet_w)
    assert b.private_meter_w.sum() > a.private_meter_w.sum()


def test_parallel_shards_and_building_reductions(population, tmp_path):
    b = load_bundle(population)
    b["building"][:] = ["a", "a", "b", "c", "c", "a", "b", "c"]
    a = simulate(b, n_days=14, output=tmp_path/"full")
    c = simulate(b, n_days=14, workers=2, chunk_size=3)
    for key in ("private_meter_w", "private_gain_w", "wet_w", "occupancy", "sleeping", "cycles"):
        np.testing.assert_array_equal(getattr(a, key), getattr(c, key))
    assert (tmp_path/"full/household_metadata.json").exists()
    assert a.private_meter_w.dtype == a.wet_w.dtype == np.float32
    assert not np.any(a.sleeping & ~a.occupancy)
    assert min(a.private_meter_w.min(), a.private_gain_w.min(), a.wet_w.min()) >= 0
    np.testing.assert_allclose(a.cycles["kwh"].sum(), a.wet_w.sum(dtype=float)/4000, atol=1e-9, rtol=0)
    reduced = simulate(b, n_days=14, mode="buildings", chunk_size=2, output=tmp_path)
    seen = set()
    for path in tmp_path.glob("buildings-*.npz"):
        with np.load(path) as data:
            for j, key in enumerate(data["building"]):
                assert key not in seen
                seen.add(key)
                np.testing.assert_allclose(data["private_meter_w"][j],
                                           a.private_meter_w[b["building"] == key].sum(axis=0, dtype=float))
    assert seen == set(b["building"])
    summary = simulate(b, n_days=14, mode="shards", chunk_size=3, output=tmp_path)
    assert len(list(tmp_path.glob("shard-*/traces.npz"))) == 3
    assert summary["mean_private_kwh_per_dwelling"] == pytest.approx(reduced["mean_private_kwh_per_dwelling"])
    assert summary["cycles"] == simulate(b, n_days=14, mode="summary")["cycles"]


def test_regional_pool_and_schedule_week(population):
    result = simulate(population, n_days=24)
    pool = to_regional_profile_pool(result)
    assert isinstance(pool, regional.ProfilePool)
    n = len(pool.keys)
    steps = regional.WEEK+regional.RECOVERY
    traits = [SimpleNamespace(wet_delay_max_h=[24]*3)]*n
    dwellings = SimpleNamespace(profiles=np.arange(n), building=np.arange(n), count=np.ones(n), traits=traits)
    source = pool.evaluation_first
    replay = SimpleNamespace(weather=SimpleNamespace(weeks={"winter": 0}), pools={"winter": pool},
                             dwellings=dwellings, profile_steps=[source],
                             occupied={"winter": pool.occupancy[:, source:source+steps]})
    delta, moves = regional.schedule_week(SimpleNamespace(weight=np.ones(n)), replay, "winter",
                                          np.ones((steps, n)), False)
    assert moves and np.abs(delta).max() > 0
    np.testing.assert_allclose(delta.sum(axis=0), 0, atol=1e-7)
    result.wet_w[0, 0, 0] += 1
    with pytest.raises(ValueError, match="ledger"):
        to_regional_profile_pool(result)


def test_distribution_against_simulate_days(population):
    oracle(population, "distribution")
    with np.load(population/"oracle.npz") as archive:
        power, home, sleep = archive["profiles"].transpose(2, 0, 1)
        counts = archive["counts"].sum(axis=0)
    # More independent fast draws reduce Monte Carlo noise in the comparison
    # against the 96 much more expensive reference household-days.
    fast = simulate(population, n_days=365)
    assert fast.private_meter_w.mean() == pytest.approx(power.mean(), rel=.06)
    assert abs(fast.occupancy.mean()-home.mean()) < .02
    assert abs(fast.sleeping.mean()-sleep.mean()) < .02
    for slots in (slice(68, 88), slice(0, 24)):
        def share(w):
            return w.reshape(-1, 96)[:, slots].sum()/w.sum()
        assert abs(share(power)-share(fast.private_meter_w)) < .025
    rates = np.bincount(fast.cycles["channel"][fast.cycles["start"] >= 0], minlength=5)/(365*8)
    np.testing.assert_allclose(rates, counts/96, atol=.035, rtol=0)


def test_numpy_only_cross_interpreter(population, tmp_path):
    script = """
import sys
from urban_energy.nonhvac_fast import simulate
simulate(sys.argv[1], n_days=10, output=sys.argv[2])
assert not {'pandas', 'sklearn', 'catboost', 'lightgbm', 'household_simulator'}.intersection(sys.modules)
"""
    subprocess.run([str(PYTHON), "-B", "-c", script, str(population), str(tmp_path)],
                   env=dict(os.environ, PYTHONPATH=str(ROOT/"src")), check=True)
    result = simulate(population, n_days=10)
    with np.load(tmp_path/"traces.npz", allow_pickle=False) as data:
        for name in ("private_meter_w", "private_gain_w", "wet_w", "occupancy", "sleeping", "cycles"):
            np.testing.assert_array_equal(getattr(result, name), data[name])


def test_optional_equipment_and_sync_from_changed_source(population, tmp_path):
    import shutil

    root = tmp_path/"household_simulator/engine"
    root.mkdir(parents=True)
    for name in ("config", "appliance_simulation", "energy_load_simulation"):
        shutil.copyfile(SIMULATOR/f"household_simulator/engine/{name}.py", root/f"{name}.py")
    with (root/"energy_load_simulation.py").open("a") as f:
        f.write("\nLIGHTING_SIMULATION_MONTH = 6\nDRYER_TRANSFER_DELAY_MINUTES = 40\n")
    with (root/"config.py").open("a") as f:
        f.write("\nUSAGE_LEVEL_TO_DAILY_MEAN[4] = 0.91\n")
    synced = ApplianceParameters.from_simulator_package(tmp_path)
    assert synced.DRYER_TRANSFER_DELAY_MINUTES == 40
    assert synced.USAGE_LEVEL_TO_DAILY_MEAN[4] == .91
    assert np.any(synced.lighting != ApplianceParameters.default().lighting)
    b = load_bundle(population)
    for name in ("air_conditioner", "Vacuum_cleaner"):
        b[name+"_count"][:] = 1
        b[name+"_usage"][:] = 4
    b["refrigerator_count"][:] = 2
    base_run = simulate(b, n_days=7)
    for option in ("ENABLE_AIR_CONDITIONER", "ENABLE_VACUUM", "ENABLE_EXTRA_REFRIGERATORS",
                   "ENABLE_DAYTIME_MISC_LOAD"):
        changed = simulate(b, ApplianceParameters.default().with_overrides({option: True}), n_days=7)
        assert changed.private_meter_w.sum() > base_run.private_meter_w.sum()
        np.testing.assert_array_equal(changed.occupancy, base_run.occupancy)
        np.testing.assert_array_equal(changed.wet_w, base_run.wet_w)
