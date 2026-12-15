from __future__ import annotations

import csv
import gzip
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from urban_energy.study import regional_480 as study
from urban_energy.controls.equipment.emitter import emitter_heat
from urban_energy.controls.equipment.wcc_terminals import proportional_opening
from urban_energy.parameters.thermal.models import C_WATER_J_KG_K, EmitterParams, TerminalParams
from urban_energy.parameters.thermal.r2c2_iso import build_iso_2r2c_params
from urban_energy.thermal.rc import step_2r2c


def test_vectorized_split_loss_matches_production():
    rng = np.random.default_rng(13790)
    areas = rng.uniform(75, 5000, 120)
    params = [
        build_iso_2r2c_params(area, area * loss, area * capacity,
                             emitter_kind=("radiator", "underfloor", "convective")[i % 3])
        for i, (area, loss, capacity) in enumerate(
            zip(areas, rng.uniform(0.45, 3.5, len(areas)), rng.uniform(70e3, 500e3, len(areas))))
    ]
    h_air = np.array([p.h_out_W_K for p in params]) + areas * 2.5 * 0.33 * 0.25 * rng.random(len(params))
    h_mass = np.array([p.h_mass_W_K for p in params])
    h_mass_out = np.array([p.h_out_mass_W_K for p in params])
    c_air = np.array([p.c_air_J_K for p in params])
    c_mass = np.array([p.c_mass_J_K for p in params])
    air, mass, outdoor = rng.uniform(-8, 39, (3, len(params)))
    conv, rad = rng.uniform(-50, 100, (2, len(params))) * areas
    exact = study.vector_propagator(h_air, h_mass_out, h_mass, c_air, c_mass).step(
        air, mass, outdoor, conv, rad)
    reference = [
        step_2r2c(a, m, out, cv, rd, ha, hm, ca, cm, study.DT_S, ho)
        for a, m, out, cv, rd, ha, hm, ca, cm, ho in zip(
            air, mass, outdoor, conv, rad, h_air, h_mass, c_air, c_mass, h_mass_out, strict=True)
    ]
    assert np.max(np.abs(exact[0] - [r.t_air_end_C for r in reference])) < 1e-9
    assert np.max(np.abs(exact[1] - [r.t_mass_end_C for r in reference])) < 1e-9
    # Free storage, including zero conductance between the two nodes.
    free = study.vector_propagator(0, 0, 0, 2e6, 3e6).step(20, 21, -7, 900, -600)
    np.testing.assert_allclose(free, [20 + 900 * 900 / 2e6, 21 - 600 * 900 / 3e6],
                               rtol=0, atol=1e-12)


def test_regional_pv_absorption_identity():
    generation = np.array([0., 8., 12., 3.])
    base = np.array([10., 11., 1., 5.])
    controlled = np.array([1., 20., 3., 10.])
    absorbed = study.regional_pv_absorption(generation, base)
    np.testing.assert_array_equal(absorbed, [0, 8, 1, 3])
    assert np.all(absorbed <= generation)
    assert np.all(absorbed <= base)
    assert np.all(absorbed[generation == 0] == 0)
    assert (study.regional_pv_absorption(generation, controlled) - absorbed).sum() * study.DT_H == 0.5
    # A PV owner's surplus can serve a neighbouring building in regional accounting.
    pv, load = np.array([10., 0.]), np.array([2., 9.])
    assert study.regional_pv_absorption(pv.sum(), load.sum()) == 10
    assert study.regional_pv_absorption(pv, load).sum() == 2


def test_wfh_selects_closest_weighted_prefix_and_keeps_original_traits(monkeypatch):
    # Existing cluster-0 weight is 5 of 20. The closest prefix adds 2 + 5.
    rows = [dict(egid=egid, w_h=w) for egid, w in zip("abc", (2, 5, 6), strict=True)]
    dwellings = study.Dwellings(np.array([0, 0, 1, 1, 2]), np.array([0, 2, 4]), np.array([2, 2, 1]),
                               np.array([1, 1, 0, 1, 1]), (), np.zeros(5, dtype=bool))
    ranking = {("wfh", "a", 1): 0, ("wfh", "b", 1): 1, ("wfh", "c", 0): 2, ("wfh", "a", 0): 3}
    monkeypatch.setattr(study, "stable_int", lambda *key: ranking[key])
    baseline, baseline_meta = study.assign_wfh_twins(rows, dwellings, (0, 2), None)
    assert baseline is dwellings
    assert baseline_meta["achieved_cluster0_share"] == 0.25
    twin, meta = study.assign_wfh_twins(rows, dwellings, (0, 2), 0.65)
    np.testing.assert_array_equal(twin.profiles, [1, 3, 0, 3, 1])
    np.testing.assert_array_equal(dwellings.profiles, [1, 1, 0, 1, 1])
    assert twin.traits is dwellings.traits and twin.accepts is dwellings.accepts
    assert meta == dict(occupancy_scenario="expanded_wfh", target_cluster0_share=0.65,
                        achieved_cluster0_share=0.60, promoted_dwellings=2)


def test_dr_potential_uses_signed_windows_and_excludes_recovery():
    size = study.WEEK + study.RECOVERY
    slots = np.arange(size) % study.STEPS_DAY

    def power(changes):
        watts = np.full((size, 2), 5e6)
        for slot, delta in changes.items():
            watts[slots == slot, 0] += delta * 1e6
        if changes:
            watts[study.WEEK:] += 100e6
        return watts

    base = SimpleNamespace(physics=SimpleNamespace(hp=power({}), cool=power({})),
                           inputs=SimpleNamespace(wet=power({})))
    stag = SimpleNamespace(
        physics=SimpleNamespace(hp=power({51: 100, 52: 3, 59: -1, 60: 100, 68: -4, 87: 1, 88: 100}),
                                cool=power({68: 0.5, 59: 0.25})),
        inputs=SimpleNamespace(wet=power({39: 100, 40: -2, 59: 1, 60: 100, 68: -3, 87: 1, 88: 100})),
    )
    assert study.dr_potential(SimpleNamespace(weight=np.array([2, 3])), base, stag) == dict(
        hp_evening_shed_mwh=8.75, wet_evening_shed_mwh=7, hp_daytime_add_mwh=7.875,
        wet_daytime_add_mwh=-3.5, evening_total_shed_mwh=15.75, daytime_total_add_mwh=4.375,
    )


@pytest.mark.parametrize(("growth", "counts"), [
    ("1pct", [32145, 151291, 14467, 16300]), ("2pct", [40704, 195462, 19384, 20584]),
])
def test_location_equity_covers_herus_frames(growth, counts):
    root = Path(__file__).resolve().parents[2]
    population = study.load_herus_population(root / "HERUS_ABM_data", growth=growth)
    assert set(study.LOCATION_BY_COMMUNE) == {r["id_city"] for r in population}
    assert [len(ids) for ids in study.STALAN2012.values()] == [17, 6, 4]
    assert study.LOCATION_BY_COMMUNE["5516"] == "Intermediate"
    empty = SimpleNamespace(rows=[], weight=np.array([]), dw_weight=np.array([]),
                            dwellings=SimpleNamespace(building=np.array([], dtype=int)))
    cells = study.location_equity(empty, population, {}, {})
    assert len(cells) == 6
    assert [sum(c[key] for c in cells) for key in
            ("pop_buildings", "pop_dwellings", "pop_hp_buildings", "pop_pv_buildings")] == counts
    if growth == "1pct":
        assert [c["pop_buildings"] for c in cells] == [13125, 13488, 2309, 1042, 1681, 500]


def test_location_equity_weights_native_mfh_and_keeps_numerators():
    row = {"class": "MFH", "dwelling_class": "SFH", "id_city": "5516",
           "dwelling_count": 1, "heatingSystem": "HeatPump", "pvAdopted": True}
    stock = SimpleNamespace(rows=[row], weight=np.array([4.0]), dw_weight=np.array([4.0]),
                            dwellings=SimpleNamespace(building=np.array([0])),
                            tolerance=np.array([1.5]), never=np.array([False]))
    base = SimpleNamespace(physics=SimpleNamespace(air=np.full((study.WEEK, 1), 20.0),
                                                  called=np.array([False])), moves=[])
    stag = SimpleNamespace(physics=SimpleNamespace(air=np.full((study.WEEK, 1), 18.0),
                                                  called=np.array([True])),
                           moves=[study.Move(0, 0, "washer", 68, 76, 0.5, "evening")])
    arms = {"baseline": base, "direct_2h_staggered": stag}
    metrics = {"winter": {arm: dict(occupied_cold_K_h_per_dw=np.array([7.0]),
                                   occupied_hot_28_K_h_per_dw=np.array([14.0]),
                                   wet_kwh_shifted=np.array([0.5])) for arm in arms}}
    [cell] = [c for c in study.location_equity(stock, [row], {"winter": (arms, None)}, metrics)
              if c["pop_buildings"]]
    assert (cell["location_tier"], cell["class"]) == ("Intermediate", "MFH")
    assert cell["pop_hp_buildings"] == cell["pop_pv_buildings"] == cell["n_sampled_dwellings"] == 1
    assert cell["thin_support"]
    outcome = cell["weeks"]["winter"]["direct_2h_staggered"]
    assert outcome == dict(occupied_cold_dwelling_K_h=28.0, occupied_hot_28_dwelling_K_h=56.0,
                           willingness_violation_dwellings=4.0, wet_kwh_shifted=2.0,
                           chore_delay_total_task_h=8.0, cold_K_h_per_dw_day=1.0,
                           hot_28_K_h_per_dw_day=2.0, share_willingness_violation=1.0,
                           wet_kwh_shifted_per_dw=0.5, chore_delay_h_per_dw=2.0)


def make_stock(n=12):
    trait = study.Traits(1.0, 1.5, False, True, (4, 4, 4), (True, True, True))
    dwellings = study.Dwellings(np.arange(n), np.arange(n), np.ones(n, dtype=int),
                                np.zeros(n, dtype=int), (trait,) * n, np.ones(n, dtype=bool))
    parameters = dict(area_m2=100.0, w_h=1.0, heatingSystem="HeatPump", raw_heating_system="HeatPump",
                      area_roof_solar_m2=0.0, pvAdopted=False, dwelling_class="SFH",
                      cooling_capacity_W=3000.0, cooling_cop=3.0, ua_W_K=250.0,
                      c_J_K=2e6, emitter_kind="radiator")
    rows = [dict(parameters, egid=f"fixture_{i}") for i in range(n)]
    return study.Stock(rows, dwellings, {"SFH": 0.0, "MFH": 0.0})


def test_wcc_emitter_and_cop_match_production():
    stock = make_stock(4)
    air = np.array([17., 20., 22., 27.])
    for alpha in (0., 0.25, 1.):
        opening = TerminalParams(room_feedback_alpha=alpha, feedback_reference_C=20.0,
                                 close_offset_K=1.0, proportional_band_K=2.0)
        for outdoor, offset in [(0.0, 0.0), (-7.0, 5.0), (14.0, 0.0)]:
            expected = []
            for i, temperature in enumerate(air):
                emitter = EmitterParams(ua_emitter_W_K=stock.emitter_ua[i],
                                        max_flow_kg_s=stock.max_mc[i] / C_WATER_J_KG_K)
                request = emitter_heat(emitter, proportional_opening(temperature, 20., opening),
                                       45.0 - outdoor + offset, temperature).q_W
                expected.append(min(request, stock.heat_capacity[i]))
                assert emitter_heat(emitter, 1.0, 52.0, 20.0).q_W == pytest.approx(stock.heat_capacity[i])
            np.testing.assert_allclose(study.heat_output(stock, air, outdoor, alpha, offset=offset),
                                       expected, rtol=0, atol=1e-10)
    assert study.COP.cop_at(2.0, 45.0) == pytest.approx(3.0)
    assert study.COP.cop_at(-35.0, 60.0) == 1.8
    assert study.COP.cop_at(19.0, 24.0) == 5.5


def test_weather_48h_mean_is_causal_and_wraps_year_boundary():
    outdoor = np.arange(240, dtype=float)
    weather = study.Weather((), outdoor, np.zeros(240), np.zeros((240, 3)), {})
    expected = [np.mean(outdoor[(i - np.arange(192)) % len(outdoor)]) for i in range(len(outdoor))]
    np.testing.assert_allclose(weather.outdoor_48h, expected, rtol=0, atol=1e-12)


def test_heating_season_hysteresis_room_guard_and_output_mask():
    limits = np.array([13., 13., 13., 14.])
    air = np.array([19.29, 20.0, 19.3, 20.0])
    on, active = study.heating_status(limits, np.array([False, True, False, False]), 13.0, 15.0, air)
    np.testing.assert_array_equal(on, [False, True, False, True])
    np.testing.assert_array_equal(active, [True, False, False, True])
    on, active = study.heating_status(limits, on, 14.6, 18.0, air)
    assert not on.any() and not active.any()
    on, active = study.heating_status(limits, on, 12.4, 13.0, air)
    assert on.all() and active.all()

    stock = make_stock(4)
    jitter = np.array([((study.stable_int("hg", row["egid"]) % 201) / 100 - 1) * 1.5
                       for row in stock.rows])
    np.testing.assert_allclose(stock.heating_limit_C, 15.5 + jitter, rtol=0, atol=0)
    heat = study.heat_output(stock, air, 17.0, study.ALPHA, active_mask=np.array([True, False, False, True]))
    assert np.all(heat[[0, 3]] > 0.0)
    np.testing.assert_array_equal(heat[[1, 2]], 0.0)
    np.testing.assert_array_equal(study.heat_output(stock, air, 17.0, study.ALPHA), 0.0)


def test_heating_latch_replays_across_a_boundary_inside_hysteresis_band():
    stock = make_stock(1)
    outdoor = np.full(12, stock.heating_limit_C[0])
    weather = study.Weather((), outdoor, np.zeros(12), np.zeros((12, 3)), {})
    initial = study.ThermalState(np.full(1, 20.0), np.full(1, 20.0), np.ones(1, dtype=bool))
    zeros = np.zeros((12, 1))
    inputs = (zeros, zeros, zeros, np.ones((12, 1), dtype=int))
    whole = study.simulate(stock, weather, study.Inputs(*inputs), 0, initial)
    prefix = study.simulate(stock, weather, study.Inputs(*(value[:5] for value in inputs)), 0, initial)
    suffix_inputs = study.Inputs(*(value[5:] for value in inputs))
    suffix = study.simulate(stock, weather, suffix_inputs, 5, prefix.final)
    assert prefix.final.heating_on[0]
    assert study.baseline_replay_error(suffix.final, whole.final) < 1e-9
    reset = study.simulate(stock, weather, suffix_inputs, 5, (prefix.final.air, prefix.final.mass))
    assert reset.heat[0, 0] == 0.0 < suffix.heat[0, 0]


def test_staggered_2h_restart_peak_is_lower_than_synchronized():
    n = 12
    stock = make_stock(n)
    np.testing.assert_array_equal(np.bincount(stock.cohort), [4, 4, 4])
    shape = (study.WEEK, n)
    zeros = np.zeros(shape)
    inputs = study.Inputs(zeros, zeros, zeros, np.ones(shape, dtype=int))
    weather = study.Weather((), np.full(study.WEEK, 5.), np.zeros(study.WEEK), np.empty((study.WEEK, 3)), {})
    initial = np.full(n, 20.), np.full(n, 20.)
    sync, stagger = (study.simulate(stock, weather, inputs, 0, initial, arm=arm, season="winter")
                     for arm in ("direct_2h_sync", "direct_2h_staggered"))
    np.testing.assert_array_equal(sync.hp[68:76], 0.0)
    assert np.all(sync.hp[76] > 0.0)
    for cohort, end in enumerate((76, 78, 80)):
        mask = stock.cohort == cohort
        assert np.all(stagger.hp[end - 8:end, mask] == 0.0)
        assert np.all(stagger.hp[end, mask] > 0.0)
    restart = np.arange(study.WEEK) % study.STEPS_DAY >= 76
    assert stagger.hp[restart].sum(axis=1).max() < sync.hp[restart].sum(axis=1).max()


def test_wet_cycles_conserve_energy_and_change_thermal_state():
    n = study.WEEK + study.RECOVERY
    watthours = np.zeros((n, 3))
    # Private washer and dryer run before the solar window, and a last-day
    # dishwasher is deferred into the 48-hour recovery period.
    watthours[36:39, 1] = [1600., 400., 100.]
    watthours[39:41, 2] = [600., 500.]
    watthours[study.WEEK - 25:study.WEEK - 23, 0] = [1000., 300.]
    jobs = [
        (study.Cycle(1, 36, 39), study.Cycle(2, 39, 41)),
        (study.Cycle(0, study.WEEK - 25, study.WEEK - 23),),
    ]
    awake = np.ones(n, dtype=bool)
    awake[41] = False
    pv = np.zeros(n)
    pv[41:54] = 1.0
    pv[study.WEEK + 40:study.WEEK + 60] = 1.0
    result, moved = study.shift_cycles(watthours, jobs, awake, pv, (24, 4, 4))
    np.testing.assert_allclose(result.sum(axis=0), watthours.sum(axis=0), rtol=0, atol=1e-10)
    assert len(moved) == 3
    assert moved[0][2] - moved[0][1] == moved[1][2] - moved[1][1]
    assert moved[0][2] > 41
    assert moved[-1][2] >= study.WEEK
    assert sum(item[3] for item in moved) == pytest.approx(watthours.sum() * study.WH_KWH)
    for device, source, target, _, _ in moved:
        assert awake[target]
        channel = study.WET_DEVICES.index(device)
        cycle = next(c for group in jobs for c in group if c.channel == channel)
        np.testing.assert_array_equal(result[target:target + cycle.end - source, channel],
                                       watthours[source:cycle.end, channel])

    delta = (result - watthours).sum(axis=1)[:, None]
    zero = np.zeros((n, 1))
    inputs = study.Inputs(watthours.sum(axis=1)[:, None], zero, watthours.sum(axis=1)[:, None],
                          np.zeros((n, 1), dtype=int))
    shifted = inputs.with_wet(delta)
    np.testing.assert_array_equal(shifted.meter - inputs.meter, delta)
    np.testing.assert_array_equal(shifted.gain - inputs.gain, 0.5 * delta)
    stock = make_stock(1)
    weather = study.Weather((), np.full(n, 18.), np.zeros(n), np.zeros((n, 3)), {})
    initial = np.full(1, 20.), np.full(1, 20.)
    baseline = study.simulate(stock, weather, inputs, 0, initial)
    changed = study.simulate(stock, weather, shifted, 0, initial)
    assert changed.air[36, 0] < baseline.air[36, 0]
    assert changed.mass[36, 0] < baseline.mass[36, 0]


def test_lv95_official_conversion_example():
    lat, lon = study.lv95_to_wgs84(2_700_000, 1_100_000)
    assert lat == pytest.approx(46 + 2 / 60 + 38.86 / 3600, abs=2e-6)
    assert lon == pytest.approx(8 + 43 / 60 + 49.80 / 3600, abs=2e-6)


def test_summer_shed_uses_only_active_window_and_keeps_negative_values():
    slots = np.arange(study.WEEK + study.RECOVERY) % study.STEPS_DAY
    active = (slots >= 68) & (slots < 80)
    base = np.full((len(slots), 2), 4000.0)
    stagger = np.zeros_like(base)
    stagger[active] = [3000, 5000]
    stagger[study.WEEK:] = 9999
    summer = {arm: SimpleNamespace(physics=SimpleNamespace(cool=values))
              for arm, values in (("baseline", base), ("direct_2h_staggered", stagger))}
    np.testing.assert_array_equal(study.summer_peak_shed(None, summer), [1, -1])


@pytest.mark.parametrize("coupled", [True, False])
def test_spatial_fallback_uses_separate_thermal_and_pv_donors(monkeypatch, coupled):
    def building(egid, grid_x, heating, pv, dwellings, kind="MFH_medium"):
        return dict(egid=egid, grid_x=grid_x, grid_y=0, is_new_build=False,
                    dwelling_class=kind, heatingSystem=heating, pvAdopted=pv, dwelling_count=dwellings)

    rows = [building("a", 1, "DistrictHeating", False, 8), building("b", 2, "DistrictHeating", False, 12),
            building("c", 3, "HeatPump", True, 8), building("d", 4, "Other", True, 10)]
    if coupled:
        for row in rows:
            row["sampling_component"] = "coupled_existing"
    weight = np.array([1, 3, 2, 6])
    stock = SimpleNamespace(rows=rows, weight=weight, dw_weight=weight * [8, 12, 8, 10])
    population = rows + [
        building("fallback", 5, "DistrictHeating", True, 11),
        building("exact", 6, "HeatPump", True, 9),
        building("unknown", 7, "DistrictHeating", True, 16, "MFH_large"),
    ]
    powers = np.array([-2.0, 2.0, 11.0, 13.0])
    hot = np.array([2.0, 6.0, 15.0, 17.0])
    monkeypatch.setattr(study, "winter_peak_shed", lambda *_: {
        key: powers for key in (*study.CARRIERS, "HeatPump_5h", "wet_evening_kw")
    })
    monkeypatch.setattr(study, "summer_peak_shed", lambda *_: powers)
    values = dict(occupied_cold_K_h_per_dw=hot, occupied_hot_K_h_per_dw=hot,
                  occupied_hot_28_K_h_per_dw=hot, wet_kwh_shifted=powers)
    metrics = {season: {arm: values for arm in study.ARMS} for season in ("winter", "summer")}
    annual_pv = np.array([0.0, 0.0, 40.0, 80.0])
    cells = {g["grid_x"]: g for g in study.spatial_grids(stock, population, metrics, None, None, annual_pv)}
    assert cells[1]["summer_peak_shed_kw"] == -2.0
    fallback, exact, unknown = (cells[i] for i in (5, 6, 7))
    assert exact["summer_peak_shed_kw"] == 11.0 and exact["pv_50_annual_mwh"] == 40.0
    assert exact["n_fallback_imputed"] == 0 and exact["n_without_stratum_estimate"] == 0
    assert unknown["n_fallback_imputed"] == 0 and unknown["n_without_stratum_estimate"] == 1
    assert fallback["n_fallback_imputed"] == int(coupled)
    assert fallback["n_without_stratum_estimate"] == int(not coupled)
    if coupled:
        assert fallback["summer_peak_shed_kw"] == fallback["wet_shifted_kwh_week"] == 1.0
        assert fallback["summer_overheat_28_staggered_kh_per_dw"] == pytest.approx((2 * 8 + 6 * 36) / 44)
        assert fallback["pv_50_annual_mwh"] == 70.0
    else:
        assert fallback["summer_peak_shed_kw"] is None


def test_24_building_dashboard_smoke(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(root)
    study.main(["--limit", "24", "--output-dir", str(tmp_path)])

    def reject_constant(name):
        pytest.fail(f"non-finite JSON value {name}")

    path = tmp_path / "dashboard_data.json"
    with path.open() as stream:
        data = json.load(stream, parse_constant=reject_constant)
    with gzip.open(tmp_path / "dashboard_data.json.gz", "rb") as stream:
        assert stream.read() == path.read_bytes()
    assert {"meta", "annual_baseline", "weeks", "sensitivities", "equity", "spatial_grids",
            "buildings_table", "inspector_buildings"} <= data.keys()
    assert data["meta"]["sample_buildings"] == 24
    assert data["meta"]["provenance"]["weather_label"] == "TMYx (Lausanne AP)"
    assert data["meta"]["population_buildings"] == 32145
    assert data["meta"]["survey_rows"] == 985
    assert data["meta"]["appliance_trajectories_per_season"] == {"winter": 160, "spring": 160}
    assert data["meta"]["annual_steps"] == 35040
    assert data["meta"]["annual_week_final_replay_max_error_K"] < 1e-9
    assert max(data["meta"]["propagator_parity"].values()) < 1e-9
    annual = data["annual_baseline"]
    assert set(annual["monthly"]) == {str(m) for m in range(1, 13)}
    assert set(annual["seasonal"]) == {"winter", "spring", "summer", "autumn"}
    assert annual["seasonal"]["winter"]["hp_cooling_mwh_e"] == 0.0
    assert sum(m["steps"] for m in annual["monthly"].values()) == 35040
    assert annual["total"]["pv_70"]["generation_mwh"] == pytest.approx(
        annual["total"]["pv_50"]["generation_mwh"] * 1.4)
    assert len(data["spatial_grids"]) == 1464
    assert sum(g["n_buildings"] for g in data["spatial_grids"]) == 32145
    assert len(data["buildings_table"]) == len(data["inspector_buildings"]) == 24
    for row in data["buildings_table"]:
        if not row["pvAdopted"]:
            assert row["installed_kwp_50"] == row["installed_kwp_70"] == row["pv_50_annual_mwh"] == 0
        assert set(row["winter"]) == set(row["summer"]) == set(study.ARMS)
    expected_starts = {"winter": "-01-15", "spring": "-04-16", "summer": "-08-07"}
    required_kpis = {"HeatPump", "DistrictHeating", "Other", "total_electric", "appliances",
                     "pv_50", "pv_70", "comfort", "willingness_violations", "recovery_48h"}
    for week, start in expected_starts.items():
        summary = data["weeks"][week]
        assert summary["start"][4:10] == start
        assert set(summary["arms"]) == set(study.ARMS)
        baseline = summary["arms"]["baseline"]
        for arm, result in summary["arms"].items():
            assert required_kpis <= result["kpis"].keys()
            assert {"Gas", "Oil", "Wood"} <= result["kpis"]["Other"]["raw_heating_system"].keys()
            assert abs(result["kpis"]["appliances"]["wet_energy_balance_kwh"]) < 1e-8
            curves = result["timeseries_15min"]
            assert set(curves) >= {"timestamps", "t_out_C", "hp_elec_mw", "cool_elec_mw", "non_hvac_mw",
                                   "wet_mw", "total_elec_mw", "pv_50_mw", "pv_70_mw", "dh_th_mw",
                                   "mean_t_air_hp", "mean_t_air_dh", "mean_t_air_other"}
            assert all(len(series) == 672 for series in curves.values())
            for coverage in ("pv_50", "pv_70"):
                pv = result["kpis"][coverage]
                base_pv = baseline["kpis"][coverage]
                assert pv["private_self_consumed_mwh"] <= pv["regional_absorption_mwh"]
                assert pv["regional_absorption_mwh"] <= pv["generation_mwh"] + 1e-9
                assert pv["delta_E_reg_mwh"] == pytest.approx(
                    pv["regional_absorption_mwh"] - base_pv["regional_absorption_mwh"], abs=1e-5)
            if arm.startswith("direct"):
                assert result["kpis"]["willingness_violations"]["called_dwellings"] >= 0
    inspector = next(iter(data["inspector_buildings"].values()))
    assert set(inspector["weeks"]) == set(expected_starts)
    for record in inspector["weeks"].values():
        assert math.isfinite(record["initial_t_air_C"])
        assert math.isfinite(record["initial_t_mass_C"])
        assert isinstance(record["initial_heating_on"], bool)
        for curves in record["arms"].values():
            assert {"t_air_C", "t_mass_C", "hp_elec_kw", "dh_th_kw", "non_hvac_kw",
                    "wet_kw", "pv_50_kw", "pv_70_kw", "occupied", "blinds_on"} <= curves.keys()
            assert all(len(series) == 672 for series in curves.values())
    sensitivities = data["sensitivities"]
    assert set(sensitivities["alpha_winter"]) == {"0.0", "0.25", "1.0"}
    assert set(sensitivities["weekend_spring"]) == {"true", "false", "enabled_minus_disabled"}
    assert set(sensitivities["pv_coverage"]) == {"pv_50", "pv_70"}
    assert len(data["equity"]) == 24
    expected_csv_rows = {"annual_baseline": 17, "weekly_kpis": 15, "weekly_timeseries_15min": 10080,
                         "spatial_grids": 1464, "buildings_table": 24, "equity": 24}
    for file, expected in expected_csv_rows.items():
        with (tmp_path / f"{file}.csv").open(newline="") as stream:
            assert sum(1 for _ in csv.DictReader(stream)) == expected


@pytest.mark.parametrize("growth,technology,fallback,cells", [
    ("1pct", "M1M2M3", 0, 0), ("1pct", "TE", 571, 253),
    ("2pct", "M1M2M3", 147, 82), ("2pct", "TE", 500, 194),
])
def test_full_frame_spatial_coverage_and_renovations(monkeypatch, growth, technology, fallback, cells):
    """Use real frames and the approved draws, with zero outcomes and no physical replay."""
    from urban_energy.study.regional_scenarios import SCENARIO_SPECS

    spec = SCENARIO_SPECS[f"{growth}_{technology.lower()}_routine"]
    path = spec.sample_path(study.OUTPUT)
    if not path.is_file():
        pytest.skip("Requires the local study and prepared TE designs")
    population = study.load_herus_population(growth=growth, scenario=technology)
    rows = study.load_sample(path, None)
    weight = np.array([r["w_h"] for r in rows])
    stock = SimpleNamespace(rows=rows, weight=weight, dw_weight=weight * [r["dwelling_count"] for r in rows])
    zeros = np.zeros(len(rows))
    monkeypatch.setattr(study, "winter_peak_shed", lambda *_: {
        key: zeros for key in (*study.CARRIERS, "HeatPump_5h", "wet_evening_kw")
    })
    monkeypatch.setattr(study, "summer_peak_shed", lambda *_: zeros)
    values = dict(occupied_cold_K_h_per_dw=zeros, occupied_hot_K_h_per_dw=zeros,
                  occupied_hot_28_K_h_per_dw=zeros, wet_kwh_shifted=zeros)
    metrics = {season: {arm: values for arm in study.ARMS} for season in ("winter", "summer")}
    grids = study.spatial_grids(stock, population, metrics, None, None, zeros)
    assert sum(g["n_fallback_imputed"] for g in grids) == fallback
    assert sum(bool(g["n_fallback_imputed"]) for g in grids) == cells
    assert all(g["n_without_stratum_estimate"] == 0 and g["pv_50_annual_mwh"] == 0 for g in grids)
    for field, states in (("lr_share", {"LR"}), ("hr_share", {"HR"}), ("renovated_share", {"LR", "HR"})):
        assert math.fsum(g["n_buildings"] * g[field] for g in grids) == pytest.approx(
            sum(r["renovationState"] in states for r in population))
    if technology == "TE":
        for row in rows:
            del row["sampling_component"]
        assert study.spatial_grids(stock, population, metrics, None, None, zeros,
                                   allow_factorized_fallback=True) == grids
