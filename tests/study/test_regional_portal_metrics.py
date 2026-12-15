"""Numerical regression and schema-v2 packaging checks using fixtures and the frozen pair."""
import json

import pytest

from urban_energy.study import herus_sampler, regional_dashboard as dash
from urban_energy.study import regional_portal_metrics as metrics, regional_scenarios as runner


def test_energy_unknown_carrier_and_coincident_hp_peak(tmp_path):
    sample = tmp_path / "sample.csv"
    sample.write_text("area_m2,w_h\n100,2.5\n250,1\n")
    total = dict(hp_heating_mwh_e=1, hp_cooling_mwh_e=2, dh_mwh_th=3,
                 other_by_raw_heating_system={"Gas": 4, "Oil": 5, "Wood": 6, "Electric": 0},
                 total_electric_mwh_e=20, pv_50=dict(generation_mwh=30, regional_absorption_mwh=10))
    week = dict(arms={"baseline": {"timeseries_15min": dict(non_hvac_mw=[3, 4], hp_elec_mw=[2, 1],
                                                           cool_elec_mw=[1, 5])}},
                dr_potential={"evening_total_shed_mwh": -1.4})
    bundle = dict(annual_baseline=dict(total=total), weeks=dict(winter=week, summer=week),
                  meta=dict(weighted_dwellings=10))
    stock = dict(n_buildings=4, pv_n=2, hp_n=1, dh_n=1, renovated_n=2, lr_n=1, hr_n=1)
    kpis = metrics.quadrant_kpis(bundle, sample, stock)
    assert kpis["ht_conditioned_era_m2"] == 500
    assert kpis["heating_primary_energy_kwh_m2_yr"] == pytest.approx(
        2 * (3.008 + 3 * 0.875 + 4 * 1.165 + 5 * 1.307 + 6 * 1.774))
    assert kpis["hp_peak_kw"] == 6000
    assert kpis["hp_peak_kw_per_dw"] == 600 and kpis["domestic_peak_kw_per_bldg"] == 1000
    assert kpis["winter_flexibility_kwh_per_step"] == -10
    for season in ("winter", "summer"):
        key = f"{season}_flexibility_mwh_per_h"
        assert kpis[key] == pytest.approx(-1.4 / 35)
        definition = metrics.METRIC_DEFINITIONS[key]
        assert definition["unit"] == "MWh/h"
        for lang in ("en", "zh"):
            assert "35" in definition[f"definition_{lang}"] and "MW" in definition[f"definition_{lang}"]
    assert kpis["annual_pv_demand_ratio"] == 1.5
    assert kpis["regional_self_sufficiency"] == 0.5
    assert kpis["regional_self_consumption"] == pytest.approx(1 / 3)
    assert kpis["ev_peak_kw"] is None and kpis["ev_status"] == "unmodelled"
    total["other_by_raw_heating_system"]["Electric"] = 1
    with pytest.raises(ValueError, match="Electric"):
        metrics.primary_energy(total, sample)


def test_frozen_pair_portal_and_grid_masks(tmp_path):
    root = runner.study.OUTPUT
    if not (root / runner.BUNDLE).is_file():
        pytest.skip("Requires the local frozen study")
    runner.verify_frozen(root)
    stats = dash.build_portal(root, tmp_path, scenario_ids=runner.LEGACY_PAIR)
    runner.verify_frozen(root)
    assert stats["grid_count"] == 1470
    data = tmp_path / "data"
    core = json.loads((data / "core.json").read_bytes())
    spatial = json.loads((data / "spatial_overview.json").read_bytes())
    assert core["default_id"] == runner.S1 and core["legacy_pair"] == list(runner.LEGACY_PAIR)
    assert core["baseline_2024"]["year"] == 2024
    assert json.loads((data / "validation.json").read_bytes()) == dash.load_validation_summary(root)
    methods = json.loads((data / "methods.json").read_bytes())
    assert methods["meta"]["sample_buildings"] == 480 and methods["sensitivities"]["alpha_winter"]
    xy = list(zip(spatial["geo"]["grid_x"], spatial["geo"]["grid_y"], strict=True))
    assert xy == sorted(set(xy))
    a, b = [spatial["growth"][g]["n_buildings"] for g in ("1pct", "2pct")]
    assert a.count(None) == 6 and b.count(None) == 4
    assert sum(x != y for x, y in zip(a, b) if x and y) == 812
    for key, area, intensity, ratio, suff, consumption, winter, summer, renovated, hp, pv, peaks in [
        (runner.S1, 16464348.76, 102.5000, .929353, .331157, .356330, 2602.92, 1218.54,
         4774, 14467, 16300, (73399.3, 37697.1)),
        (runner.S2, 21661264.83, 72.7634, .936032, .356926, .381318, 2688.97, 2925.77,
         4803, 19384, 20584, (94018.5, 38881.6)),
    ]:
        spec = runner.SCENARIO_SPECS[key]
        entry = core["scenarios"][key]
        kpis, stock = entry["kpis"], entry["stock"]
        assert kpis["ht_conditioned_era_m2"] == pytest.approx(area, abs=.005)
        assert kpis["heating_cooling_primary_energy_kwh_m2_yr"] == pytest.approx(intensity, abs=.00005)
        assert kpis["annual_pv_demand_ratio"] == pytest.approx(ratio, abs=5e-7)
        assert kpis["regional_self_sufficiency"] == pytest.approx(suff, abs=5e-7)
        assert kpis["regional_self_consumption"] == pytest.approx(consumption, abs=5e-7)
        assert kpis["winter_flexibility_kwh_per_step"] == pytest.approx(winter, abs=.005)
        assert kpis["summer_flexibility_kwh_per_step"] == pytest.approx(summer, abs=.005)
        for season in ("winter", "summer"):
            hourly = kpis[f"{season}_flexibility_mwh_per_h"]
            assert hourly == pytest.approx(kpis[f"{season}_flexibility_kwh_per_step"] * 4 / 1000)
        assert round(kpis["summer_flexibility_mwh_per_h"], 1) == (4.9 if key == runner.S1 else 11.7)
        assert (kpis["domestic_peak_kw"], kpis["hp_peak_kw"]) == pytest.approx(peaks)
        assert (stock["hp_n"], stock["pv_n"], stock["renovated_n"]) == (hp, pv, renovated)
        assert kpis["renovated_share"] == renovated / stock["n_buildings"]
        assert kpis["hp_adoption_share"] == hp / stock["n_buildings"]
        counts = spatial["growth"][spec.growth]["n_buildings"]
        mask = [n is None for n in counts]
        for cols in (spatial["growth"][spec.growth], spatial["stock"][spec.stock_key], spatial["outcomes"][key]):
            assert all([v is None for v in array] == mask for array in cols.values())
        assert sum(x or 0 for x in spatial["stock"][spec.stock_key]["renovated_n"]) == renovated
        assert set(spatial["outcomes"][key]) == set(dash.SPATIAL_OUTCOMES)
        assert (tmp_path / entry["detail_url"]).stat().st_size <= 5_000_000
        assert "spatial_grids" not in json.loads((tmp_path / entry["detail_url"]).read_bytes())


def _fixture_bundle(row):
    ts = {k: [1.0] * 96 for k in ("wet_mw", "hp_elec_mw", "cool_elec_mw", "mean_t_air_hp",
                                    "mean_t_air_dh", "non_hvac_mw", "t_out_C")}
    arm = dict(timeseries_15min=ts, kpis=dict(pv_50={}, comfort={"all": {}}, appliances={},
                                             willingness_violations={}, unused="exclude"))
    week = dict(arms={k: arm for k in dash.OVERVIEW_ARMS}, dr_potential={"evening_total_shed_mwh": 1})
    total = dict(hp_heating_mwh_e=1, hp_cooling_mwh_e=2, dh_mwh_th=3, other_by_raw_heating_system={},
                 total_electric_mwh_e=20, pv_50=dict(generation_mwh=30, regional_absorption_mwh=10))
    cell = dict(grid_x=row["grid_x"], grid_y=0, lat=46, lon=6, n_buildings=1, n_dwellings=1,
                sampled_egids=["A"], **dict.fromkeys(dash.SPATIAL_OUTCOMES, 0))
    return dict(meta=dict(weighted_dwellings=1, provenance={"weather_label": "fixture"}),
                annual_baseline=dict(total=total, monthly={"1": total}), equity=[], buildings_table=[row],
                weeks={s: week for s in ("winter", "spring", "summer")}, sensitivities={"alpha_winter": {}},
                inspector_buildings={"A": {}}, spatial_grids=[cell])


def test_deterministic_eight_slot_portal_and_unresolved_rejection(tmp_path, monkeypatch):
    def population(root, *, growth, scenario):
        return [dict(egid="A", grid_x=int(growth[0]), grid_y=0, dwelling_count=1, dwelling_class="SFH",
                     is_new_build=False, heatingSystem="HeatPump", pvAdopted=True,
                     renovationState="LR" if scenario == "TE" else "HR")]

    monkeypatch.setattr(herus_sampler, "load_herus_population", population)
    monkeypatch.setattr(dash, "load_method_reference", lambda *_: {"flowcharts": dash._method_flowcharts()})
    root, out = tmp_path / "study", tmp_path / "portal"
    for spec in runner.SCENARIO_SPECS.values():
        folder = root / spec.directory
        folder.mkdir(parents=True, exist_ok=True)
        sample = spec.sample_path(root)
        sample.parent.mkdir(parents=True, exist_ok=True)
        sample.write_text("egid,area_m2,w_h\nA,100,1\n")
        fixture = _fixture_bundle(population(root, growth=spec.growth, scenario=spec.technology.upper())[0])
        (folder / runner.BUNDLE).write_text(json.dumps(fixture))

    def package():
        stats = dash.build_portal(root, out, boundary_geojson=root / "missing")
        assert stats["core_bytes"] <= 450_000 and stats["spatial_bytes"] <= 1_700_000
        assert stats["scenario_count"] == stats["inspector_count"] == 8
        return {p.relative_to(out): runner.sha256(p) for p in out.rglob("*") if p.is_file()}

    assert package() == package()
    assert not (root / "diagrams").exists()
    assert len(list((out / "diagrams").glob("*.drawio"))) == 2
    core = json.loads((out / "data/core.json").read_bytes())
    assert core["schema_version"] == 2 and core["scenario_order"] == list(runner.SCENARIO_ORDER)
    assert core["water"]["status"] == "placeholder" and core["water"]["water_reuse_pct"] == 15
    assert all(v["definition_zh"] and v["definition_en"] for v in core["metric_definitions"].values())
    for entry in core["scenarios"].values():
        assert (out / entry["inspectors_dir"] / "A.json").is_file()
        assert (out / entry["detail_url"]).is_file()
        arms = entry["summary"]["weeks"]["winter"]["arms"]
        assert list(arms) == list(dash.OVERVIEW_ARMS)
        assert len(arms["baseline"]["diurnal_96"]["wet_mw"]) == 96
        assert "unused" not in arms["baseline"]["kpis"]
        assert "spatial_grids" not in entry["summary"]
    fixture["spatial_grids"][0]["winter_peak_shed_kw"] = None
    (root / runner.SCENARIO_SPECS[runner.S2].directory / runner.BUNDLE).write_text(json.dumps(fixture))
    with pytest.raises(ValueError, match="unresolved"):
        package()
