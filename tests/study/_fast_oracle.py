"""Run only in the pinned model interpreter. Never patch a fitted predictor."""
from pathlib import Path
import sys

import numpy as np
import pandas as pd

import prepare_joint_weeks_appliances as weeks
from household_simulator import dr_predict
from household_simulator.engine import energy_load_simulation as energy
from household_simulator.engine.pipeline_simulate import simulate_one_household
from household_simulator.inputs import load_households
from household_simulator.models import load_models
from household_simulator.simulation import simulate_days
from urban_energy.nonhvac_fast import ApplianceParameters, assemble_days, load_bundle, render_day
from urban_energy.nonhvac_fast.compiler import ACTIVITIES
from urban_energy.nonhvac_fast.behavior import hourly


def close(a, b, tol=1e-12):
    np.testing.assert_allclose(a, b, rtol=0, atol=tol)


def inference(i, f, bundle, m):
    hid = bundle["ids"][i]
    seed = weeks.seed_for(hid, "stock")
    sim = simulate_one_household(0, f, seed=seed, **energy._simulate_kwargs(m))
    row = sim["sim_row"]
    assert sim["gmm_pred"] == bundle["native_cluster"][i]
    for device in weeks.DEVICES:
        row[device+"_usage_level"] = row[device+"_usage"]
    frame = pd.DataFrame([row])
    for group in ("stock", "usage"):
        for col, model in m[group+"_models"].items():
            assert bundle[col][i] == row[col]
            expected = np.zeros_like(bundle["prob_"+col][i])
            expected[model.classes_.astype(int)] = model.predict_proba(frame[m[group+"_features"]])[0]
            close(bundle["prob_"+col][i], expected/expected.sum())
    for name, col in (("washer_dryer_shared", "washer_dryer_shared"),
                      ("fixed_time_washer_dryer", "fixed_time_use_washer_dryer")):
        model = m[name+"_model"]
        assert bundle[col][i] == (row[col] == "Yes")
        close(bundle["prob_"+col][i], model.predict_proba(frame[m[name+"_features"]])[0])
        assert bundle["classes_"+col].tolist() == model.classes_.tolist()
    expected = dr_predict.build_dr_probability_table(frame)
    close(bundle["response"][i], expected[bundle["response_names"]].to_numpy()[0])
    for path in dr_predict.DEFAULT_ARTIFACT_DIR.glob("*.json"):
        prediction = dr_predict.predict_artifact(frame, dr_predict.load_artifact(path.parent, path.stem))
        close(bundle["dr_"+path.stem][i], prediction.to_numpy()[0])
    for variant, cluster in enumerate((sim["gmm_pred"], 0)):
        for j, name in enumerate(ACTIVITIES):
            model = m["ctvmm_models"][name]
            values = []
            for h in range(24):
                for prev in range(2):
                    record = dict(state_t=prev, hour=h, gmm_labels=cluster)
                    record.update({k: row.get(k, np.nan) for k in model.features if k not in record})
                    x = pd.DataFrame([record])
                    for cat in model.categorical:
                        x[cat] = x[cat].astype(str).replace("nan", "Unknown")
                    values.append(model.model.predict_proba(x[model.features], thread_count=1)[0, 1])
            close(bundle["transition"][bundle["tuple_index"][i, variant], j], np.reshape(values, (24, 2)))
    rng = np.random.default_rng(seed)
    occ = rng.random(24)
    rng.random(14)  # shared + twelve stock draws + fixed time
    draws = np.r_[occ, rng.random(144)].reshape(1, 1, 7, 24)
    home, acts, _ = hourly(bundle, np.array([i]), [True], 0, "", draws=draws)
    close(home[0, 0], sim["occ_24"])
    close(acts[0, 0], [sim["act_seqs"][k] for k in ACTIVITIES])
    return sim


def parity(sim):
    p = ApplianceParameters.default().with_overrides({"base_sensible_fraction": weeks.BASE_SENSIBLE_FRACTION})
    close(p.lighting, [energy.lighting_probability(i//4, i%4) for i in range(96)])
    expected, actual = [], []
    sim["sim_row"]["television_count"] = 2
    sim["sim_row"]["desktop_and_laptop_count"] = 2
    sim["sim_row"]["desktop_and_laptop_usage"] = 4
    sim["sim_row"]["Total_number_members"] = 3
    for day in range(24):
        if day:
            sim["occ_24"] = np.ones(24, int)
            sim["act_seqs"]["sleeping"] = (np.arange(24) < 7).astype(int)
            for key, seq in sim["app_use"].items():
                seq[:] = 0
                if key in weeks.WET_CHANNELS:
                    if key == "dishwasher":
                        seq[20] = 1
                    elif key.startswith("shared") == (day % 2 == 0):
                        seq[21 if day % 3 else 5] = 1
                else:
                    seq[9:11] = seq[18:20] = 1
        a, b = np.random.default_rng(day), np.random.default_rng(day)
        expected.append(weeks.render_day(sim, a))
        actual.append(render_day(sim, b, p))
        for k in range(2):
            close(expected[-1][k], actual[-1][k], 1e-8)
        for x, y in zip(expected[-1][2], actual[-1][2], strict=True):
            assert x[:2] == y[:2]
            close(x[2], y[2], 1e-8)
        assert a.random() == b.random()
    args = ("test", weeks.times_for("winter"))
    old = weeks.assemble_days(*args, expected)
    new = assemble_days(*args, actual, p)
    for k in range(2):
        close(old[k], new[k], 1e-8)
    for k in (2, 3):
        for row, other in zip(old[k], new[k], strict=True):
            assert row.keys() == other.keys()
            for key, v in row.items():
                if isinstance(v, float):
                    close(v, other[key], 1e-8)
                else:
                    assert v == other[key], (key, v, other[key])
    assert any(r["cross_midnight_tail_restored"] for r in old[2])


def distribution(frame, b, models, directory):
    # Re-render the unmodified simulate_days outputs with the exact daily RNG to
    # expose full wet jobs for the wrapper, including invisible dryer tails.
    profiles, counts = [], []
    days = 12
    for i, hid in enumerate(b["ids"]):
        seed = weeks.seed_for(hid, "stock")
        loads, hours, fixed, *_ = simulate_days(frame.iloc[[i]], models, days, seed=seed)
        daily = []
        for d in range(days):
            h = hours[hours.day == d+1]
            sim = dict(occ_24=h.occupancy.to_numpy(), sim_row=fixed.iloc[0], gmm_pred=b["native_cluster"][i],
                       act_seqs={"sleeping": h.activity_sleeping.to_numpy()},
                       app_use={k[10:]: h[k].to_numpy() for k in h if k.startswith("appliance_")})
            day = weeks.render_day(sim, np.random.default_rng(seed+d*1000+100000))
            close(day[0][:, 0], loads.total_kw.to_numpy()[d*96:(d+1)*96]*1000, 1e-8)
            daily.append(day)
        # Pad recovery so the wrapper's hard-coded 21-day release guard applies.
        empty = np.zeros((96, 3))
        empty[:, 1] = 1
        daily += [(empty, np.zeros((96, 5)), [])]*(24-days)
        values, wet, rows, _ = weeks.assemble_days(hid, weeks.times_for("winter"), daily)
        profiles.append(values[:days*96, [0, 4, 5]])
        counts.append(np.bincount([r["channel"] for r in rows if r["start"] < days*96], minlength=5))
    np.savez(directory/"oracle.npz", profiles=profiles, counts=counts)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    models = load_models()
    b = load_bundle(directory)
    _, frame = load_households(directory/"roster.csv", models)
    if sys.argv[2] == "inference":
        for i in (0, 1):
            sim = inference(i, frame.iloc[[i]].reset_index(drop=True), b, models)
            parity(sim)
    else:
        distribution(frame, b, models, directory)
