import csv
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from urban_energy.study import baseline_validation as validation
from urban_energy.study import regional_480 as a3


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def inventory_row(egid, **changes):
    return {
        "egid": str(egid), "x": "2536254", "y": "1159430", "id_city": "5586", "is_synthetic": "False",
        "class": "SFH", "period": "1961-1970", "construction_year": "1965",
        "n_dwellings": "1", "area_era_m2": "180", "area_roof_solar_m2": "100",
        "num_floors": "2", "area_footprint_m2": "75", "installed_capacity_kW": "0",
        "beginning_of_pv_installation": "No PV", "heating_device": "electric",
        "heating_device_2012": "oil_boiler", "system_heating1_update": "2025-04-01",
        "energy_heating_kWh_y": "14000", "energy_hotwater_kWh_y": "1300",
        "solar_potential_kWh": "12000", "REN_LD_AN": "100000", "REN_LE_AN": "100000", **changes,
    }


def test_2024_stock_dates_devices_renovation_and_area(tmp_path):
    path = tmp_path / "inventory.csv"
    write_csv(path, [
        inventory_row(1, area_era_m2="12", beginning_of_pv_installation="2024-07-01",
                      installed_capacity_kW="17", REN_LE_AN="2024", REN_LD_AN="2025"),
        inventory_row(2, heating_device="heat_pump", beginning_of_pv_installation="2025-01-01",
                      installed_capacity_kW="30", REN_LD_AN="2019", REN_LE_AN="2020"),
        inventory_row(3, heating_device="wood", beginning_of_pv_installation="2023-11-14"),
        inventory_row(4, heating_device="district_heating", beginning_of_pv_installation="2024-12-31"),
        inventory_row(5, is_synthetic="True"),
    ])
    rows = {row["egid"]: row for row in validation.load_2024_stock(path)}
    assert set(rows) == {"1", "2", "3", "4"}
    direct = rows["1"]
    assert direct["carrier_2024"] == "DirectElectric"
    assert direct["carrier_2012"] == "Oil"
    assert direct["post_2024_update"]
    assert direct["area_source"] == "building_inventory_era_repaired_geom"
    assert direct["area_m2"] == pytest.approx(127.5)
    assert direct["pv_kwp"] == 17
    assert direct["pv_capacity_source"] == "observed"
    assert direct["pv_exposure"] == pytest.approx(184 / 366)
    assert direct["renovationState"] == "LR"
    assert rows["2"]["renovationState"] == "HR"
    assert rows["2"]["pv_commissioned"] == date(2025, 1, 1)
    assert rows["2"]["pv_kwp"] == 0 and not rows["2"]["pvAdopted"]
    assert rows["2"]["pv_exposure"] == 0
    assert rows["3"]["renovationState"] == "NotRenovated"
    assert rows["2"]["h_spec_W_m2K"] < direct["h_spec_W_m2K"] < rows["3"]["h_spec_W_m2K"]
    assert rows["3"]["pv_kwp"] == 10
    assert rows["3"]["pv_capacity_source"] == "roof_fallback"
    assert rows["3"]["pv_exposure"] == 1
    assert rows["4"]["pv_exposure"] == pytest.approx(1 / 366)
    assert all(row["cooling_capacity_W"] == 0 for row in rows.values())


def test_strata_reproducible_and_ht_census(tmp_path):
    path = tmp_path / "inventory.csv"
    write_csv(path, [inventory_row(i, heating_device=carrier)
                     for i, carrier in enumerate(validation.CARRIERS, start=1)])
    population = validation.load_2024_stock(path)
    sample = validation.sample_2024(population, n=6)
    assert sample == validation.sample_2024(list(reversed(population)), n=6)
    assert {row["carrier_2024"] for row in sample} == set(validation.CARRIERS.values())
    direct = next(row for row in sample if row["carrier_2024"] == "DirectElectric")
    assert direct["heatingSystem"] == "Other"
    assert direct["raw_heating_system"] == "DirectElectric"
    assert validation.ht_total(sample, [1] * 6) == {"estimate": 6, "standard_error": 0, "rse_pct": 0}


def test_ht_finite_population_variance():
    rows = [dict(is_new_build=False, dwelling_class="SFH", heatingSystem="Other",
                 carrier_2024="Gas", pvAdopted=False, N_h=4)] * 2
    result = validation.ht_total(rows, [1, 3])
    assert result["estimate"] == 8
    assert result["standard_error"] == pytest.approx(np.sqrt(8))
    assert result["rse_pct"] == pytest.approx(100 * np.sqrt(8) / 8)


def test_leap_year_civil_mapping_preserves_real_time_and_warmup(tmp_path):
    path = tmp_path / "hourly.csv"
    first_end = datetime(2023, 12, 15, 23, tzinfo=timezone.utc)
    last_end = datetime(2024, 12, 31, 23, tzinfo=timezone.utc)
    rows = []
    for hour in range(int((last_end - first_end).total_seconds() / 3600) + 1):
        stamp = first_end + timedelta(hours=hour)
        rows.append(dict(timestamp_utc=stamp.isoformat(), year=stamp.year,
                         t_out_C=stamp.hour, ghi_W_m2=0))
    write_csv(path, rows)
    weather, clock = validation.load_historical_weather(path)
    years = clock[-35136:]
    utc = weather.starts[-35136:]
    assert len(utc) == 366 * 96
    assert len(set(utc)) == len(utc)
    assert all(right - left == timedelta(minutes=15) for left, right in zip(utc, utc[1:]))
    assert years.stamps[0].isoformat() == "2024-01-01T00:00:00+01:00"
    assert years.stamps[-1].isoformat() == "2024-12-31T23:45:00+01:00"
    assert utc[0].isoformat() == "2023-12-31T23:00:00+00:00"
    assert weather.outdoor[-35136] == 0  # Source 00:00 UTC labels the end of the hour.
    assert clock.stamps[-35136 - validation.WARMUP].date() == date(2023, 12, 18)
    feb = years.slot[years.day == date(2024, 2, 29).toordinal()]
    spring = years.slot[years.day == date(2024, 3, 31).toordinal()]
    autumn = years.slot[years.day == date(2024, 10, 27).toordinal()]
    assert feb.tolist() == list(range(96))
    assert len(spring) == 92 and not np.isin(np.arange(8, 12), spring).any()
    assert len(autumn) == 100 and all((autumn == slot).sum() == 2 for slot in range(8, 12))
    assert np.all(weather.pv_specific == 0)


def test_solar_transposition_zero_at_night_and_produces_by_day():
    hours = [datetime(2024, 6, 21, hour, tzinfo=timezone.utc) for hour in (0, 11, 12, 13)]
    facade, pv = validation.solar_driver(hours, np.array([3, 650, 700, 600]))
    assert facade[0] == 0
    assert np.all(pv[0] == 0)
    assert np.all(facade[1:] > 0)
    assert np.all(pv[1:] > 0)
    assert pv.shape == (4, 3)


def test_pv_accrues_only_on_and_after_commissioning():
    days = np.array([date(2024, 6, 30).toordinal(), date(2024, 7, 1).toordinal()])
    commissioned = np.array([days[0] - 100, days[1], date(2025, 1, 1).toordinal()])
    power = validation.pv_power(np.full((2, 3), 0.6), np.array([3, 6, 10]),
                                day=days, commissioned_day=commissioned)
    np.testing.assert_allclose(power, [[1800, 0, 0], [1800, 3600, 0]], rtol=0, atol=1e-9)


def test_monthly_energy_and_carrier_closure_catches_both_ledgers():
    monthly = {1: {"heat": 9, "Gas": 4, "DirectElectric": 5, "hp": 0},
               2: {"heat": 6, "Gas": 4, "DirectElectric": 2, "hp": 0}}
    annual = {"heat": 15, "Gas": 8, "DirectElectric": 7, "hp": 0}
    assert not any(validation.closure_errors(monthly, annual, ("Gas", "DirectElectric")).values())
    monthly[1]["DirectElectric"] += 1
    annual["Gas"] -= 2
    errors = validation.closure_errors(monthly, annual, ("Gas", "DirectElectric"))
    assert errors["Gas"] == 2
    assert errors["DirectElectric"] == 1
    assert errors["carrier_sum"] == -2
    assert errors["largest_monthly_carrier"] == 1


def test_report_serialization_preserves_closure_precision():
    annual_mwh = np.float64(1_181_579.919226677)
    encoded = json.dumps(validation.json_value({"heat": annual_mwh, "unknown": np.float64(np.nan)}),
                         allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded == {"heat": annual_mwh, "unknown": None}


def test_electric_and_gas_bridge_arithmetic():
    electric = validation.electricity_bridge(100, 3, 12, 22, 7, 40, 50, 60)
    assert electric["gross"] == 137
    assert electric["pv_self_consumption"] == -7
    assert electric["gkat1020_net_grid_import"] == 130
    assert electric["bridged_total"] == 280
    gas = validation.gas_bridge(67, 21, 0.88, 24)
    assert gas["gkat1020_purchased_GWh_fuel"] == 100
    assert gas["bridged_total_GWh_fuel"] == 124
    with pytest.raises(ValueError, match="efficiency"):
        validation.gas_bridge(1, 1, 0, 0)
    assert validation.compare("P", 115, 100, pct=15)["status"] == "pass"
    assert validation.compare("P", 84, 100, pct=15)["status"] == "investigate"


def test_vaud_bridge_exports_own_comparison_for_each_scenario(tmp_path, monkeypatch):
    counts = [{"name": "Included", "id_city": "1"}, {"name": "Excluded", "id_city": "2"}]
    summary = {"source": "test"}
    for meter in ("electricity", "gas"):
        summary[f"{meter}_distribution"] = {year: {"clean_communes": ["Included"]} for year in ("2024", "2022")}
    stages = ("low", "central", "high")
    electric = {stage: {"bridged_total": total} for stage, total in zip(stages, (103., 110., 120.))}
    gas = {stage: {"bridged_total_GWh_fuel": total, "gas_boiler_efficiency": 0.88}
           for stage, total in zip(stages, (219., 254., 280.))}
    population = [dict(id_city=commune, carrier_2024="Gas", energy_heating_kWh_y=400e6,
                       energy_hotwater_kWh_y=40e6) for commune in ("1", "2")]
    monkeypatch.setattr(validation, "matched_domain", lambda *args: (None, None, {"registry_all_res_dwellings": 10}))
    monkeypatch.setattr(validation, "vaud_deliveries",
                        lambda *args: {"menages_GWh": 100., "indefini_GWh": 1., "hors_menages_GWh": 100.})
    monkeypatch.setattr(validation, "electric_domain", lambda *args: {"estimates_GWh_e": electric})
    monkeypatch.setattr(validation, "gas_domain", lambda *args: {"estimates": gas})
    check = validation.check_vaud(None, population, counts, tmp_path, summary, None)
    report = dict(scorecard=[], checks=[check] + [
        {"check": check_id, "metrics": {table: []}} for check_id, table in
        ((2, "distributions"), (4, "diurnal_96"), (5, "temperature_bins"), (6, "sion_cut_rebound_96"))
    ])
    validation.write_results(report, tmp_path)
    with (tmp_path / "validation_tables/vaud_meter_bridge.csv").open(newline="") as stream:
        csv_rows = list(csv.DictReader(stream))
    stored = json.loads((tmp_path / "validation_report.json").read_text())["checks"][0]["metrics"]
    assert stored["gas"][0]["regener_gkat1020"]["GWh_fuel"] == pytest.approx(500.0)
    for rows in (csv_rows, stored["table"]):
        for meter, totals in (("electricity", [103, 110, 120]), ("gas", [219, 254, 280])):
            matches = {r["scenario"]: r for r in rows if str(r["year"]) == "2024" and r["scope"] == "clean"
                       and r["metric"] == f"2024-model {meter} bridge"}
            assert set(matches) == set(stages)
            for key in ("modeled", "bridged_total", "scenario_signed_error_GWh", "signed_error", "signed_error_pct"):
                actual = [float(matches[stage][key]) for stage in stages]
                assert len(set(actual)) == 3
                assert actual == pytest.approx(totals if key in ("modeled", "bridged_total")
                                               else [total - 100 for total in totals])


def test_annual_private_energy_keeps_individual_replay_assignments():
    replay = SimpleNamespace(
        dwellings=SimpleNamespace(profiles=np.array([1, 0, 1])),
        profile_steps=np.array([0, 1, 0, 1, 1]),
        spring=np.array([False, False, True, True, True]),
        pools={"winter": SimpleNamespace(meter=np.array([[10, 20], [30, 40]])),
               "spring": SimpleNamespace(meter=np.array([[50, 60], [70, 80]]))},
    )
    annual = validation.annual_private_kWh_by_dwelling(replay, first=1)
    np.testing.assert_allclose(annual, np.array([270, 190, 270]) * a3.WH_KWH)


def test_free_running_summer_delivers_no_heating_or_cooling(tmp_path, monkeypatch):
    path = tmp_path / "inventory.csv"
    write_csv(path, [inventory_row(1, heating_device="heat_pump")])
    rows = validation.sample_2024(validation.load_2024_stock(path), n=1)
    rows[0]["cooling_capacity_W"] = 5000.0
    trait = a3.Traits(1.0, 1.5, False, True, (4, 4, 4), (True, True, True))
    dwellings = a3.Dwellings(np.array([0]), np.array([0]), np.array([1]),
                             np.array([0]), (trait,), np.array([True]))
    stock = a3.Stock(rows, dwellings, {"SFH": 0.0})
    first = datetime(2050, 5, 31, 23, 30)
    stamps = tuple(first + timedelta(minutes=15 * i) for i in range(8))
    weather = a3.Weather(stamps, np.full(8, 5.0), np.zeros(8), np.zeros((8, 3)), {})
    zeros = np.zeros((8, 1))
    inputs = a3.Inputs(zeros, zeros, zeros, np.ones_like(zeros, dtype=int))
    replay = SimpleNamespace(weather=weather, inputs=lambda start, stop: a3.Inputs(
        inputs.meter[start:stop], inputs.gain[start:stop], inputs.wet[start:stop], inputs.occupied[start:stop]))
    monkeypatch.setattr(a3, "warm_state", lambda *args: a3.ThermalState(
        np.array([19.0]), np.array([19.0]), np.array([True])))
    run = validation.run_annual(stock, replay, validation.Calendar.from_stamps(stamps), passive=True)
    assert run.summer["active"]["jja_heating_GWh_th"] > 0
    assert run.summer["no_cooling"]["jja_heating_GWh_th"] > 0
    assert run.summer["passive"]["jja_heating_GWh_th"] == 0.0
    assert run.summer["passive"]["jja_cooling_GWh_e"] == 0.0


@pytest.mark.parametrize(("hours", "rest", "starts", "resume"), [
    (1, 2, [0, 3, 6, 9, 12, 15, 18, 21], 76),
    (2, 4, [0, 6, 12, 18], 80),
])
def test_sion_timing_and_scoring(hours, rest, starts, resume):
    slots = np.arange(96)
    mask = validation.cut_protocol(slots, hours, rest)
    expected = [slot for start in starts for slot in range(4 * start, 4 * (start + hours))]
    assert slots[mask].tolist() == expected
    reference = np.full(96, 0.8)
    test = np.where(mask, 0.0, reference)
    test[resume + 1] = 1.6
    score = validation.cut_metrics(reference, test, hours, rest)
    assert score["evening_shed_over_ref_day_mean"] == pytest.approx(1)
    assert score["evening_recovery_peak_slot"] == resume + 1
    assert score["recovery_peak_minutes_after_cut"] == 15
    assert score["evening_recovery_peak_vs_reference_18_20"] == pytest.approx(2)
    assert score["daily_energy_payback_fraction"] == pytest.approx(1 / len(expected))
    assert score["daily_energy_avoided_kWh_dw"] == pytest.approx(len(expected) * 0.8 * a3.DT_H)


def test_sion_warms_ideal_thermostat_and_pairs_each_cut_with_its_own_reference(monkeypatch):
    cut_at = 15 * a3.STEPS_DAY
    start = datetime(2024, 3, 1)
    clock = validation.Calendar.from_stamps(tuple(
        start + timedelta(minutes=15 * slot) for slot in range(cut_at + a3.STEPS_DAY)
    ))
    stock = SimpleNamespace(rows=[{}], hp=np.array([True]), weight=np.ones(1), dw_weight=np.ones(1))
    mechanical_snapshot, ideal_snapshot = object(), object()
    run = SimpleNamespace(stock=stock, cut_snapshot=mechanical_snapshot)
    replay = SimpleNamespace(weather=object(), inputs=lambda start, stop: (start, stop))
    calls = []

    def simulate(stock, weather, inputs, start, initial, *, alpha, civil_slots, hp_cut=None):
        calls.append((alpha, start, hp_cut is not None))
        assert weather is replay.weather
        assert inputs[0] == start
        np.testing.assert_array_equal(civil_slots, clock.slot[slice(*inputs)])
        if start < cut_at:
            assert (alpha, start, inputs[1]) == (1.0, cut_at - 14 * a3.STEPS_DAY, cut_at)
            return SimpleNamespace(final=ideal_snapshot)
        assert initial is (ideal_snapshot if alpha == 1.0 else mechanical_snapshot)
        power = np.full((96, 1), 2000.0 if alpha == 1.0 else 1000.0)
        air = np.full((96, 1), 20.0)
        if hp_cut is not None:
            power[hp_cut] = 0
            resume = 72 + hp_cut[72:84].sum()
            power[resume] = 2800 if alpha == 1.0 else 1200
            air[hp_cut] -= 0.8 if alpha == 1.0 else 1.2
        return SimpleNamespace(hp=power, air=air)

    monkeypatch.setattr(a3, "simulate", simulate)
    monkeypatch.setattr(validation, "free_cooldown", lambda *args: {})
    field = {key: dict(reference_kw_per_hh=np.ones(96), test_kw_per_hh=np.ones(96),
                       evening_rebound_ratio_vs_ref_18_20=1.7, source_image="Sion")
             for key in validation.PROTOCOLS}
    report = validation.check_sion(run, replay, clock, cut_at, 6, field, None)["metrics"]
    assert calls == [(1.0, cut_at - 14 * a3.STEPS_DAY, False), (0.25, cut_at, False), (1.0, cut_at, False),
                     (0.25, cut_at, True), (1.0, cut_at, True), (0.25, cut_at, True), (1.0, cut_at, True)]
    rebound = "evening_recovery_peak_vs_reference_18_20"
    for protocol in report["protocols"]:
        ideal = protocol["alpha_1_0"]
        assert ideal["warmup_days"] == 14
        assert protocol["scores"][rebound]["modeled"] == pytest.approx(1.2)
        assert ideal["scores"][rebound]["modeled"] == pytest.approx(1.4)
        assert ideal["thermal_drop"]["p90"] == pytest.approx(0.8)
        np.testing.assert_allclose(ideal["curve_96"]["model_reference_kW_dw"], 2.0)
        np.testing.assert_allclose(ideal["curve_96"]["model_reference_normalized"], 1.0)
        mask = protocol["curve_96"]["cut_active"]
        np.testing.assert_allclose(ideal["curve_96"]["model_cut_kW_dw"][mask], 0)
        np.testing.assert_allclose(ideal["curve_96"]["model_cut_normalized"], ideal["curve_96"]["model_cut_kW_dw"] / 2)
        rows = [row for row in report["sion_cut_rebound_96"] if row["protocol"] == protocol["protocol"]]
        for key in ("model_reference_kW_dw", "model_cut_kW_dw", "model_reference_normalized", "model_cut_normalized"):
            np.testing.assert_allclose([row[f"alpha_1_0_{key}"] for row in rows], ideal["curve_96"][key])


def test_a3_civil_evening_airing_and_hp_only_interruption(tmp_path):
    path = tmp_path / "inventory.csv"
    write_csv(path, [inventory_row(1, heating_device="heat_pump"), inventory_row(2)])
    rows = validation.sample_2024(validation.load_2024_stock(path), n=2)
    trait = a3.Traits(1.0, 1.5, False, True, (4, 4, 4), (True, True, True))
    dwellings = a3.Dwellings(np.arange(2), np.arange(2), np.ones(2, dtype=int),
                             np.zeros(2, dtype=int), (trait,) * 2, np.ones(2, dtype=bool))
    stock = a3.Stock(rows, dwellings, {"SFH": 0.0})
    weather = a3.Weather((), np.full(2, 5.0), np.zeros(2), np.zeros((2, 3)), {})
    initial = a3.ThermalState(np.full(2, 20.0), np.full(2, 20.0), np.zeros(2, dtype=bool))
    zeros = np.zeros((2, 2))
    inputs = a3.Inputs(zeros, zeros, zeros, np.ones((2, 2), dtype=int))
    midnight = a3.simulate(stock, weather, inputs, 0, initial)
    evening = a3.simulate(stock, weather, inputs, 0, initial, civil_slots=[68, 69])
    cut = a3.simulate(stock, weather, inputs, 0, initial, civil_slots=[68, 69], hp_cut=[True, False])
    assert np.all(evening.air[0] < midnight.air[0])
    assert cut.heat[0, 0] == 0 < evening.heat[0, 0]
    assert cut.hp[1, 0] > 0
    np.testing.assert_array_equal(cut.heat[:, 1], evening.heat[:, 1])
    np.testing.assert_array_equal(cut.air[:, 1], evening.air[:, 1])
