from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

import pytest

from urban_energy.study import regional_dashboard as dash
from urban_energy.study.regional_480 import ARMS, PRIORS, STEPS_DAY


@pytest.fixture
def validation_report_paths():
    study = dash.REPO_ROOT / dash.DEFAULT_INPUT.parent
    paths = [study / filename for filename in ("validation_report.json", "baseline_ablation.json")]
    if not all(path.is_file() for path in paths):
        pytest.skip("The Lausanne validation and ablation outputs have not been generated")
    return paths


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


@pytest.fixture
def method_sources(tmp_path):
    raw = tmp_path / "raw.csv"
    consent = "Allow HEMS to control the operation"
    write_csv(raw, [{
        "id": str(i),
        "dishwasher_control": consent if i == 1 else "",
        "washer_delay_control": consent if i == 2 else "",
        "dryer_delay_control": "",
        "dishwasher_delay_time": "few hours (eg 3-4 hours)",
        "washer_delay_time": "more than one day",
        "dryer_delay_time": "unknown",
    } for i in (1, 2, 3)])
    source_hash = hashlib.sha256(raw.read_bytes()).hexdigest()
    return {
        "raw_survey_csv": str(raw),
        "crosswalk_csv": write_csv(tmp_path / "crosswalk.csv", [{
            "household_id": f"H{i}", "survey_id": str(i),
            "source_hash": source_hash, "verification_status": "verified",
        } for i in (1, 2, 3)]),
        "survey_csv": write_csv(tmp_path / "matched.csv", [{
            "household_id": f"H{i}", "housing_type": kind,
            "heating_dr_willingness_prob_always": "0.5", "heating_dr_willingness_prob_sometimes": "0.3",
            "set_point_willingness_evening_prob_mostly": "0.2", "set_point_willingness_evening_prob_sometime": "0.3",
            "temperature_set_point_change_predicted_class": tolerance,
            "set_point_willingness_evening_predicted_class": evening,
            "qb_solar_gain_factor_signature_m2": "0.07",
        } for i, kind, tolerance, evening in [
            (1, "House", "0 C / 0 F", "Rarely/Never"),
            (2, "Apartment", "1-2 C / 2-4 F", "Mostly"),
            (3, "Other", "", ""),
        ]]),
        "sample_csv": write_csv(tmp_path / "sample.csv", [{
            "egid": "EG1", "ua_W_K": 166, "area_m2": 200, "c_J_K": 21_600_000,
            "c_air_J_K": 3_600_000, "c_mass_J_K": 18_000_000, "h_out_W_K": 70,
            "h_out_mass_W_K": 96, "h_mass_W_K": 1800,
        }]),
    }


def _demo_weeks():
    fields = (
        "hp_elec_mw", "cool_elec_mw", "total_elec_mw", "pv_50_mw",
        "mean_t_air_hp", "mean_t_air_other",
    )
    return {
        season: {"arms": {
            arm: {"timeseries_15min": {
                **{field: [offset + 1] * STEPS_DAY + [offset + 2] * STEPS_DAY for field in fields},
                "wet_mw": [offset + 1] * STEPS_DAY + [2 * offset + 2] * STEPS_DAY,
                "non_hvac_mw": [offset + 5] * STEPS_DAY + [2 * offset + 8] * STEPS_DAY,
                "t_out_C": [10] * STEPS_DAY + [15] * STEPS_DAY,
                "timestamps": [
                    f"2025-{month}-{day:02}T{i // 4:02}:{i % 4 * 15:02}+01:00"
                    for day in (1, 2) for i in range(STEPS_DAY)
                ],
            }}
            for offset, arm in enumerate(ARMS)
        }}
        for season, month in (("winter", "01"), ("spring", "04"), ("summer", "08"))
    }


@pytest.mark.parametrize("with_validation", (False, True))
def test_build_dashboard_splits_core_and_inspectors(tmp_path, method_sources, with_validation, request):
    sample_bundle = {
        "meta": {"schema_version": 1, "scenario": "test", "population_buildings": 100, "provenance": method_sources},
        "annual_baseline": {"monthly": {}, "seasonal": {}, "total": {}},
        "weeks": _demo_weeks(),
        "sensitivities": {},
        "equity": [],
        "spatial_grids": [{"grid_x": 10160, "grid_y": 4610, "n_buildings": 5}],
        "buildings_table": [
            {
                "egid": "EG1",
                "heatingSystem": "HeatPump",
                "raw_heating_system": "HeatPump",
                "dwelling_class": "SFH",
                "is_new_build": True,
                "pvAdopted": True,
                "grid_x": 10160,
                "grid_y": 4610,
                "era": ">2010",
                "mass_class": "heavy",
                "area_m2": 200,
                "emitter_kind": "underfloor",
                "dwellings": 1,
            }
        ],
        "inspector_buildings": {
            "EG1": {
                "egid": "EG1",
                "heatingSystem": "HeatPump",
                "selection": ["top_winter_cold"],
                "weeks": {
                    "winter": {
                        "initial_t_air_C": 20.0,
                        "initial_t_mass_C": 20.0,
                        "arms": {"baseline": {"heat_th_kw": [4.5, 2.0], "cool_th_kw": [0.0, 0.0]}},
                    },
                    "summer": {
                        "arms": {"direct_2h_staggered": {"heat_th_kw": [0.0, 0.0], "cool_th_kw": [3.5, 1.0]}},
                    },
                },
            }
        },
        "inspector_buildings_supplemental": {},
    }
    src = tmp_path / "dashboard_data.json"
    src.write_text(json.dumps(sample_bundle), encoding="utf-8")
    out = tmp_path / "dashboard"
    if with_validation:
        for path in request.getfixturevalue("validation_report_paths"):
            shutil.copy2(path, tmp_path)

    thermal = tmp_path / "thermal.json"
    first = {"lat": 46.525, "lon": 6.625, "h_over_a_w_m2k": 2, "c_original_wh_m2k": 120, "c_geak_wh_m2k": 30}
    thermal.write_text(json.dumps({"buildings": [
        first,
        {**first, "h_over_a_w_m2k": 1, "c_geak_wh_m2k": 250},
        {**first, "lon": 6.2, "c_geak_wh_m2k": 90},
        {**first, "h_over_a_w_m2k": 0},
        {**first, "lat": None},
        {**first, "c_geak_wh_m2k": None},
    ]}), encoding="utf-8")
    stats = dash.build_dashboard(src, out, tmp_path / "missing.geojson", thermal_map_json=thermal)
    assert stats["building_count"] == 1
    assert stats["grid_count"] == 1
    assert stats["inspector_count"] == 1
    assert (out / "index.html").exists()
    assert (out / "styles.css").exists()
    assert (out / "app.js").exists()

    core = json.loads((out / "data" / "core.json").read_text(encoding="utf-8"))
    if with_validation:
        summary = core["validation_summary"]
        assert summary == dash.load_validation_summary(tmp_path)
        assert 120_000 <= stats["validation_bytes"] <= 250_000
        assert stats["validation_bytes"] < (tmp_path / "validation_report.json").stat().st_size / 10
        assert "checks" not in summary and "provenance" not in summary
        assert [row["check"] for row in summary["scorecard"]] == list(range(1, 9))
        assert len(summary["ablation"]) == 5
        assert summary["vaud"]["electricity"]["estimates"]["central"]["bridged_total"] == pytest.approx(119.94805)
        assert summary["vaud"]["gas"]["estimates"]["central"]["gkat1020_purchased_GWh_fuel"] == pytest.approx(429.79786)
        assert summary["vaud"]["electricity"]["scenario_error_pct"] == pytest.approx(
            {"low": 2.871166, "central": 10.330538, "high": 20.364114})
        assert summary["vaud"]["gas"]["scenario_error_pct"] == pytest.approx(
            {"low": 118.776456, "central": 153.711841, "high": 179.991164})
        assert summary["vaud"]["gas"]["regener_gkat1020_GWh_fuel"] == pytest.approx(500.00981)
        assert summary["vaud"]["gas"]["n_communes"] == 26
        assert summary["stock"]["coverage"]["audited_non_existing_buildings"] == 575
        assert summary["stock"]["post_2024_heating_updates"] == 3664
        assert {row["group"] for row in summary["heating"]["vintage"]} >= {"2006–2010", "2011–2024", "2025–2050"}
        matched = [row for row in summary["heating"]["vintage"]
                   if row["metric"] == "paired_regener_GWh_th" and row["n_sample"] > 0]
        assert all(row["paired_era_m2"] > 0 for row in matched)
        for season in summary["ekz"]["mfh_profiles"]["2024"].values():
            for day in ("weekday", "weekend"):
                assert len(season[day]["reference_P_over_mean_96"]) == 96
                assert len(season[day]["modeled_kW_dw_96"]) == 96
        assert len(summary["ekz"]["hp"]["temperature_bins"]) == 16
        apartment = summary["ekz"]["annual_mfh"]["2024"]
        assert apartment["modeled_kWh_dw"]["q25"] == pytest.approx(1164.95, abs=0.01)
        assert apartment["modeled_kWh_dw"]["q75"] == pytest.approx(1749.93, abs=0.01)
        assert apartment["modeled_kWh_dw"]["n_sample"] > apartment["building_mean_quantiles"]["n_sample"]
        hp = {row["dwelling_type"]: row for row in summary["ekz"]["hp"]["groups"]}
        assert hp["SFH"]["cold_p95_kW_e_dw"]["observed"] == pytest.approx(2.6444)
        assert hp["MFH"]["cold_p95_kW_e_dw"]["observed"] == pytest.approx(0.5470)
        assert hp["MFH"]["cold_p95_kW_e_dw_meter_equal"]["observed"] == pytest.approx(0.6933)
        assert summary["scorecard"][5]["classes"] == ["P"]
        protocols = summary["sion"]["protocols"]
        expected_ratios = {
            "fig9_1h_cut_2h_rest": (1.235, 1.384, 1.733),
            "fig10_2h_cut_4h_rest": (1.117, 1.250, 1.888),
        }
        report = json.loads((tmp_path / "validation_report.json").read_text())
        report_protocols = {row["protocol"]: row for row in report["checks"][5]["metrics"]["protocols"]}
        assert protocols.keys() == expected_ratios.keys()
        for key, protocol in protocols.items():
            assert all(len(values) == 96 for values in protocol["curve_96"].values() if isinstance(values, list))
            assert protocol["original_peak_shed"]["modeled"] == 1
            ideal = protocol["alpha_1_0"]
            assert ideal["warmup_days"] == 14
            assert ideal["original_peak_shed"] == 1
            assert ideal["curve_96"] == report_protocols[key]["alpha_1_0"]["curve_96"]
            assert ideal["thermal_drop"] == report_protocols[key]["alpha_1_0"]["thermal_drop"]
            assert 0 < ideal["thermal_drop"]["median"] <= ideal["thermal_drop"]["p90"]
            assert {name for name, values in ideal["curve_96"].items() if isinstance(values, list) and len(values) == 96} == {
                "model_reference_kW_dw", "model_cut_kW_dw", "model_reference_normalized", "model_cut_normalized",
            }
            rebound = "evening_recovery_peak_vs_reference_18_20"
            assert (protocol["scores"][rebound]["modeled"], ideal["scores"][rebound]["modeled"],
                    ideal["scores"][rebound]["observed"]) == pytest.approx(expected_ratios[key], abs=0.0005)
            timing = ideal["scores"]["recovery_peak_minutes_after_cut"]
            assert timing["modeled"] <= 15
            assert abs(timing["signed_error"]) <= 15
        passive = summary["cooling"]["passive"]
        assert passive["jja_heating_GWh_th"] == passive["jja_cooling_GWh_e"] == 0.0
        assert passive["above_28_occupied_dwelling_K_h"] == pytest.approx(5_098_247.69, abs=0.02)
    else:
        assert core["validation_summary"] is None
        assert stats["validation_bytes"] == 0
    assert "inspector_buildings" not in core
    assert len(core["inspector_index"]) == 1
    assert core["inspector_index"][0]["egid"] == "EG1"
    assert core["map_boundaries"] == {
        "lake": [], "study_communes": [], "context_communes": [], "missing_study_communes": [],
    }
    reference = core["method_reference"]
    assert len(reference["geak_priors"]) == 18
    for kind in ("MFH", "SFH"):
        rows = [row for row in reference["geak_priors"] if row["building_type"] == kind]
        assert len(rows) == 9
        assert rows[0]["construction_period"] == "Before 1919"
        assert rows[-1]["construction_period"] == "2011-2019"
        assert all(sum(value for key, value in row.items() if key.endswith("_p")) == pytest.approx(1)
                   for row in rows)
    assert reference["geak_priors"][0]["n"] == 2605
    assert reference["sia_380_1_2009"]["heavy"] == {"MJ_m2_K": 0.5, "Wh_m2_K": pytest.approx(138.888889)}
    assert reference["qb_era_h_signature_kW_m2_K"][">2010"] == 0.00083
    assert reference["thermal_sample"]["h_over_a_W_m2_K"]["counts"] == [1, 0, 0, 0, 0]
    assert reference["thermal_sample"]["area_m2"]["median"] == 200
    assert reference["thermal_sample"]["mass_class_counts"] == {"heavy": 1}
    assert reference["wcc"]["wcc_supply_min_C"] == PRIORS.wcc_supply_min_C

    thermal_map = reference["thermal_map"]
    [grid] = thermal_map["grids"]
    assert (grid["grid_x"], grid["grid_y"]) == (10150, 4611)
    assert grid["lat"] == pytest.approx(46.525, abs=0.002)
    assert grid["lon"] == pytest.approx(6.625, abs=0.002)
    assert grid["n"] == 2
    assert grid["h_mean"] == 1.5
    assert grid["c_orig_mean"] == 120
    assert grid["c_geak_mean"] == 140
    assert grid["tau_orig_mean"] == 90
    assert grid["tau_geak_mean"] == 132.5
    region = thermal_map["tau_comparison"]["region_42k"]
    assert region["n"] == 3
    assert region["edges"] == [0, 20, 40, 60, 80, 100, 140, 200]
    assert region["tau_orig_counts"] == [0, 0, 0, 2, 0, 1, 0]
    assert region["tau_geak_counts"] == [1, 0, 1, 0, 0, 0, 1]
    assert region["tau_orig"] == {"p10": 60, "p25": 60, "p50": 60, "p75": 90, "p90": 108}
    assert region["tau_geak"]["p50"] == 45
    assert region["c_orig"]["p50"] == 120
    assert region["c_geak"]["p50"] == 90
    assert region["h_over_a"]["p50"] == 2
    sample = thermal_map["tau_comparison"]["sample_480"]
    assert sample["n"] == 1
    assert sample["c_orig"]["p50"] == 119.4
    assert sample["c_geak"]["p50"] == 30
    assert sample["tau_orig_counts"] == [0, 0, 0, 0, 0, 0, 1]
    assert sample["tau_geak_counts"] == [0, 1, 0, 0, 0, 0, 0]
    assert sample["tau_orig"]["p50"] == pytest.approx(119.4 / 0.83, abs=0.001)
    assert sample["tau_geak"]["p50"] == pytest.approx(30 / 0.83, abs=0.001)
    assert sample["tau_fast"] == {"p10": 0.450, "p50": 0.450, "p90": 0.450}

    survey = reference["survey_stats"]
    assert survey["total_respondents"] == 3
    assert survey["matched_respondents"] == 2
    sfh, mfh = survey["by_housing"]["SFH"], survey["by_housing"]["MFH"]
    assert sfh["n"] == mfh["n"] == 1
    assert sfh["voluntary_accept_prob"]["mean"] == pytest.approx(0.4)
    assert sfh["voluntary_accept_prob"]["histogram"]["counts"] == [0, 0, 1, 0, 0]
    assert sfh["tolerance_K"] == {"0.0": 1, "1.5": 0, "3.0": 0}
    assert mfh["tolerance_K"] == {"0.0": 0, "1.5": 1, "3.0": 0}
    assert sfh["never_evening"] == 1 and mfh["never_evening"] == 0
    assert mfh["hems_consent"] == {"overall": 1, "dishwasher": 0, "washer": 1, "dryer": 0}
    assert sfh["wet_delay_max_h"]["dishwasher"]["4"] == 1
    assert sfh["wet_delay_max_h"]["washer"]["24"] == 1
    assert sfh["wet_delay_max_h"]["dryer"]["1"] == 1

    demos = reference["single_day_demo"]
    for key, date, field, expected in [
        ("winter_day", "2025-01-01", "hp_elec_mw", 1), ("summer_day", "2025-08-02", "cool_elec_mw", 2),
    ]:
        day = demos[key]
        assert day["date"] == date
        assert day["timestamps"][0].startswith(date + "T00:00")
        assert len(day["timestamps"]) == 96
        assert set(day["arms"]) == set(ARMS)
        assert day["arms"]["baseline"][field] == [expected] * 96
        assert all(len(series) == 96 for arm in day["arms"].values() for series in arm.values())
    assert demos["non_hvac_day"]["date"] == "2025-04-02"
    non_hvac = demos["non_hvac_day"]["arms"]
    assert set(non_hvac) == {"baseline", "voluntary_dual", "direct_2h_staggered"}
    for arm in non_hvac.values():
        assert arm["base_dry_mw"] == [6] * 96
        assert [dry + wet for dry, wet in zip(arm["base_dry_mw"], arm["wet_mw"])] == arm["non_hvac_mw"]

    html = (out / "index.html").read_text(encoding="utf-8")
    for key, filename in dash.DIAGRAM_FILES.items():
        source = tmp_path / "diagrams" / filename
        download = out / "diagrams" / filename
        assert source.read_bytes() == download.read_bytes()
        assert f'href="diagrams/{filename}" download' in html
        xml = ET.parse(download).getroot()
        assert xml.tag == "mxfile"
        graph = reference["flowcharts"][key]
        pages = xml.findall("diagram")
        assert [page.get("id") for page in pages] == [f"{key}-zh", f"{key}-en"]
        for i, page in enumerate(pages):
            assert page.get("name") == graph["title"][i]
            nodes = page.findall("./mxGraphModel/root/mxCell[@vertex='1']")
            edges = page.findall("./mxGraphModel/root/mxCell[@edge='1']")
            assert [node.get("id") for node in nodes] == [node["id"] for node in graph["nodes"]]
            assert all(node.find("mxGeometry") is not None for node in nodes)
            for node, data in zip(nodes, graph["nodes"]):
                assert data["title"][i] in node.get("value")
            assert {(edge.get("source"), edge.get("target")) for edge in edges} == {
                (edge["source"], edge["target"]) for edge in graph["edges"]
            }

    insp = json.loads((out / "data" / "inspectors" / "EG1.json").read_text(encoding="utf-8"))
    assert insp["egid"] == "EG1"
    assert insp["tier"] == "primary"
    assert insp["meta"]["era"] == ">2010"
    assert insp["weeks"]["winter"]["arms"]["baseline"]["heat_th_kw"] == [4.5, 2.0]
    assert insp["weeks"]["summer"]["arms"]["direct_2h_staggered"]["cool_th_kw"] == [3.5, 1.0]


def test_extract_map_boundaries(tmp_path):
    def polygon(west, south, east, north):
        return [[
            [west, south], [east, south], [east, north], [west, north], [west, south],
        ]]

    def feature(name, coordinates, *, kind="municipality", geometry="Polygon", **props):
        return {
            "type": "Feature",
            "properties": {"name": name, "kind": kind, **props},
            "geometry": {"type": geometry, "coordinates": coordinates},
        }

    lausanne = polygon(6.613152, 46.512343, 6.651553, 46.555555)
    hole = polygon(6.617, 46.52, 6.625, 46.53)[0]
    exclave = polygon(6.659, 46.612, 6.668, 46.624)
    lake = polygon(6.4, 46.41, 6.9, 46.51)
    boundary = tmp_path / "boundary.geojson"
    boundary.write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [
            feature("Lausanne", [[*lausanne, hole], exclave], geometry="MultiPolygon"),
            feature("Prilly", polygon(6.59, 46.53, 6.61, 46.55)),
            feature("Lac Léman", lake, kind="lake"),
            feature("Other lake", lake, kind="lake"),
            feature("Out of bounds", polygon(6.82, 46.53, 6.85, 46.55)),
            feature("Beyond the corner", [[[6.80, 46.67], [6.84, 46.63], [6.85, 46.68], [6.80, 46.67]]]),
            feature("Outside canton", polygon(6.7, 46.6, 6.72, 46.61), canton="FR"),
        ],
    }), encoding="utf-8")
    communes = tmp_path / "communes.csv"
    communes.write_text("id,name,sector\n5586,Lausanne,Lausanne\n5806,Jorat-Mézières,East\n", encoding="utf-8")

    boundaries = dash.load_map_boundaries(boundary, communes)
    assert boundaries["lake"] == [lake]
    assert [item["name"] for item in boundaries["context_communes"]] == ["Prilly"]
    assert boundaries["missing_study_communes"] == ["Jorat-Mézières"]
    [study] = boundaries["study_communes"]
    assert study["name"] == study["sector"] == "Lausanne"
    assert study["rings"][0][0][0] == study["rings"][0][0][-1] == [6.6132, 46.5123]
    assert study["rings"][0][1] == hole
    assert study["rings"][1] == exclave
    assert study["centroid"] == [6.6349, 46.5398]

    untagged = dash.load_map_boundaries(boundary, tmp_path / "missing.csv")
    assert untagged["study_communes"] == []
    assert [item["name"] for item in untagged["context_communes"]] == ["Lausanne", "Prilly"]


@pytest.fixture
def node():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    return node


def test_dashboard_js_syntax_valid_if_node_available(node):
    js_path = dash.ASSETS_DIR / "app.js"
    proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_bilingual_dashboard_assets():
    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []
            self.stack = []
            self.untranslated = []
            self.ablation = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            self.tags.append((tag, attrs))
            if attrs.get("id") == "validation-ablation":
                self.ablation = next((attrs for tag, attrs in reversed(self.stack) if tag == "details"), None)
            if tag not in {"meta", "link", "input", "br", "hr", "img"}:
                self.stack.append((tag, attrs))

        def handle_endtag(self, tag):
            assert self.stack.pop()[0] == tag

        def handle_data(self, data):
            if han.search(data) and not any("data-i18n" in attrs or "data-i18n-html" in attrs
                                            for _, attrs in self.stack):
                self.untranslated.append(data)

    han = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
    assets = Assets()
    assets.feed((dash.ASSETS_DIR / "index.html").read_text(encoding="utf-8"))
    tabs = [attrs for _, attrs in assets.tags if attrs.get("role") == "tab"]
    assert [(attrs["data-layer"], attrs["data-i18n"]) for attrs in tabs] == [
        ("overview", "01 Overview"), ("spatial", "02 Spatial Map"),
        ("temporal", "03 Profiles & Equity"), ("inspector", "04 Building Inspector"),
        ("method-thermal", "M1 Thermal Physics"), ("method-nonhvac", "M2 Non-HVAC Simulator"),
        ("method-dr", "M3 Framework & DR"), ("validation", "V1 Validation"),
    ]
    assert [attrs["data-i18n-aria"] for _, attrs in assets.tags if attrs.get("role") == "tablist"] == [
        "Results", "Methods & Validation",
    ]
    assert [attrs["data-lang"] for _, attrs in assets.tags if "data-lang" in attrs] == ["zh", "en"]
    by_id = {attrs["id"]: attrs for _, attrs in assets.tags if "id" in attrs}
    assert by_id["flt-search"]["data-i18n-placeholder"] == "Search EGID / era…"
    assert by_id["thermal-canvas"]["data-i18n-aria"] == "Thermal parameter map"
    assert by_id["layer-validation"]["role"] == "tabpanel"
    assert assets.ablation is not None
    assert "v1-drawer" in assets.ablation["class"].split()
    assert "open" not in assets.ablation
    assert ("summary", {"data-i18n": "Show baseline physics refinement log (A0 → A4 ablation, including evening airing)"}) in assets.tags
    assert {f"validation-{name}" for name in ("scorecard", "meter-chart", "heating-chart", "ekz-chart",
                                                 "sion-chart", "ablation", "pv", "cooling")} <= by_id.keys()
    assert not assets.untranslated
    translated_attrs = {"aria-label": "data-i18n-aria", "placeholder": "data-i18n-placeholder"}
    for _, attrs in assets.tags:
        for name, value in attrs.items():
            if name.startswith("data-i18n"):
                assert value and not han.search(value)
            elif value and han.search(value):
                assert translated_attrs.get(name) in attrs, (name, value)
    assert any(attrs.get("data-i18n-html") for _, attrs in assets.tags)
    assert all(not attrs.get(attr, "").startswith(("https:", "http:", "//"))
               for _, attrs in assets.tags for attr in ("src", "href"))
    css = (dash.ASSETS_DIR / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\.validation-sources a\s*\{[^}]*color:\s*#1d4ed8;[^}]*text-decoration:\s*underline;"
                     r"[^}]*text-underline-offset:\s*2px;", css)


def test_validation_renders_every_english_view_without_chinese(node, validation_report_paths):
    summary = dash.load_validation_summary(validation_report_paths[0].parent)
    # Run the actual language and chart renderers. The small DOM stub records generated
    # SVG, table markup, text, attributes and hover content for inspection.
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const summary = JSON.parse(fs.readFileSync(0, "utf8"));
const source = fs.readFileSync(process.argv[1], "utf8").replace(
  /\binit\(\);\s*\}\)\(\);\s*$/,
  "globalThis.view = { state, setupLanguage, setupControls, renderValidation };\n})();"
);
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.classList = {toggle: () => {}};
    this.style = {};
    this.events = {};
    this.clientWidth = 640;
    this.clientHeight = 244;
  }
  setAttribute(key, value) { this.attrs[key] = value; }
  getAttribute(key) { return this.attrs[key]; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.append(node); }
  replaceChildren(...nodes) { this.children = nodes; this.innerHTML = ""; }
  querySelector(selector) { return this.children.find((child) => "." + child.className === selector); }
  addEventListener(name, callback) { this.events[name] = callback; }
  getBoundingClientRect() { return {left: 0, top: 0, width: this.clientWidth, height: this.clientHeight}; }
}
const nodes = new Map();
const get = (id) => {
  if (!nodes.has(id)) nodes.set(id, new Element(id));
  return nodes.get(id);
};
const modes = {
  meter: ["electricity", "gas"], heating: ["eui", "peak"],
  ekz: ["winter_djf", "summer_jja", "hp"], sion: ["fig9_1h_cut_2h_rest", "fig10_2h_cut_4h_rest"],
};
const buttons = Object.fromEntries(Object.entries(modes).map(([card, values]) => [
  card, values.map((value) => {
    const button = get("#" + card + "-" + value);
    button.dataset.value = value;
    return button;
  }),
]));
const languages = ["zh", "en"].map((lang) => {
  const button = get("#lang-" + lang);
  button.dataset.lang = lang;
  return button;
});
get("#validation-ekz-day").value = "weekday";
const document = {
  documentElement: get("html"), querySelector: get,
  querySelectorAll: (selector) => {
    if (selector === "#lang-switch .seg-btn") return languages;
    const card = selector.match(/^#validation-(\w+)-tabs \.seg-btn$/)?.[1];
    return buttons[card] || [];
  },
  createElement: (tag) => new Element(tag), createElementNS: (_, tag) => new Element(tag),
};
const sandbox = {document, URL, window: {
  location: {href: "http://localhost/?lang=en"}, history: {replaceState: () => {}}, addEventListener: () => {},
}};
vm.runInNewContext(source, sandbox);
const { state, setupLanguage, setupControls, renderValidation } = sandbox.view;
setupLanguage();
setupControls();
state.core = {validation_summary: summary, meta: {}, inspector_index: []};
state.visitedLayers.add("validation");
assert.equal(document.documentElement.lang, "en");
const check = () => assert.doesNotMatch(JSON.stringify([...nodes.values()]), /\p{Script=Han}/u);
const hover = (id) => {
  const box = get("#validation-" + id + "-chart");
  const hit = box.children[0].children.find((node) => node.events.pointermove);
  hit.events.pointermove({clientX: 120, clientY: 50});
  const tooltip = box.querySelector(".chart-tooltip");
  assert.ok(tooltip.innerHTML.includes("tt-row"));
  return tooltip.innerHTML;
};
renderValidation();
const scorecard = get("#validation-scorecard").innerHTML;
assert.equal((scorecard.match(/<th scope="row">/g) || []).length, 8);
const sources = [...scorecard.matchAll(/<td class="validation-sources">(.*?)<\/td>/g)].map(([, cell]) =>
  [...cell.matchAll(/<a href="(https:\/\/[^"]+)" target="_blank" rel="noopener noreferrer">([^<]+)<\/a>/g)]);
assert.deepEqual(sources.map((row) => row.length), [2, 5, 2, 3, 2, 3, 3, 2]);
assert.deepEqual(sources.map((row) => row.map(([, , label]) => label)), [
  ["MeteoSwiss", "FSO GWR/RegBL"],
  ["Vaud RegEner", "QBuildings", "Pongelli 2023", "Cozza 2020", "SIA 384/2"],
  ["Vaud Profil climatique", "Vaud GRD Directive"],
  ["ETHZ–EKZ (Zenodo)", "Kaiser et al.", "BDEW H0"],
  ["ETHZ–EKZ (Zenodo)", "OST / WPZ"],
  ["Sidqi et al. 2020 (Sion)", "Meister 2026", "Schilt 2026"],
  ["Vaud Solar", "SFOE 2024", "Walch 2021"],
  ["Silva 2022", "Swiss ResCool"],
]);
assert.equal(sources[2][1][1].split("#")[1], "page=11");
assert.equal(sources[6][1][1].split("#")[1], "page=25");
for (const status of ["Pass", "Investigate", "Diagnostic"]) {
  assert.ok(scorecard.includes(">" + status + "<"));
}
assert.match(get("#validation-meter-note").textContent, /119\.9 GWh .*108\.7 GWh/);
assert.match(get("#validation-meter-note").textContent, /\+2\.87%, \+10\.33% and \+20\.36%/);
assert.match(scorecard, /25,379 buildings; includes 575 PopSynth imputed-status records and 3,664 post-2024 heating updates/);
assert.match(scorecard, /α=0\.25: 1\.24× · α=1\.0: 1\.38× · Sion: 1\.73×.*α=0\.25: 1\.12× · α=1\.0: 1\.25× · Sion: 1\.89×.*15 min/);
assert.match(scorecard, /2050 simulation \(ours\)/);
assert.match(hover("ekz"), /2024 apartment electricity \(ours\).*kW\/dwelling/);
assert.match(get("#validation-ablation").innerHTML, /validation-production/);
const checkStageNames = () => {
  const outsideAblation = [...nodes.entries()].filter(([id]) => !id.startsWith("#validation-ablation"));
  assert.doesNotMatch(JSON.stringify(outsideAblation), /\bA3\b/);
};
checkStageNames();
check();
for (const [card, controls] of Object.entries(buttons)) {
  for (const button of controls) {
    button.events.click();
    const mode = button.dataset.value;
    assert.equal(state.validation[card], mode);
    assert.equal(button.attrs["aria-pressed"], "true");
    if (card === "meter") {
      const bars = get("#validation-meter-chart").children[0].children.filter((node) => node.tag === "g");
      const expected = mode === "gas" ? ["#64748b", "#0f766e", "#475569", "#d97706"]
        : ["#64748b", "#0f766e", "#d97706"];
      assert.deepEqual(bars.map((group) => group.children[1].attrs.fill), expected);
      assert.match(bars[0].children[0].textContent, /Residential only \(ours\)/);
      assert.match(bars[1].children[0].textContent, /Ours total/);
      assert.match(bars[expected.length - 1].children[0].textContent, /Vaud GRD metered \(households\)/);
    }
    if (mode === "electricity") {
      assert.match(get("#validation-meter-guide").textContent, /How to read \(left to right\).*"Ours total"/);
      assert.match(get("#validation-meter-legend").innerHTML, /Common areas.*Electric hot water.*Mixed-use housing/);
    }
    if (mode === "gas") {
      assert.match(get("#validation-meter-note").textContent, /500\.0 GWh of fuel, excluding Lutry/);
      assert.match(get("#validation-meter-note").textContent, /\+118\.78%, \+153\.71% and \+179\.99%/);
      assert.match(get("#validation-meter-note").textContent, /principal customer.*non-household accounts/);
      assert.match(JSON.stringify(get("#validation-meter-chart")), /Vaud RegEner · 500\.0/);
    }
    if (mode === "eui") {
      const legend = get("#validation-heating-legend").innerHTML;
      assert.match(legend, /2024 weather run \(ours\).*2050 simulation \(ours\)/);
      assert.doesNotMatch(legend, /#6d28d9|#be123c/);
    }
    if (mode === "peak") {
      const legend = get("#validation-heating-legend").innerHTML;
      const chart = get("#validation-heating-chart").children[0];
      const fills = new Set(chart.children.filter((node) => node.tag === "rect").map((node) => node.attrs.fill));
      for (const fill of ["#6d28d9", "#be123c", "#f1f0ed"]) assert.ok(fills.has(fill));
      assert.ok(chart.children.some((node) => node.attrs.stroke === "#334155" && node.attrs["stroke-dasharray"]));
      assert.match(legend, /Design heating power \(ours, −4\.3°C\).*Cold-day peak \(ours, &lt;2°C\)/);
      assert.match(legend, /QBuildings median \(42\.8 W\/m²\).*SIA 384\/2 typical range \(25–70 W\/m²\)/);
    }
    if (card === "sion") {
      const legend = get("#validation-sion-legend").innerHTML;
      assert.match(legend, /#d97706.*Sion 73-home field test.*#0e7490.*Mechanical TRV \(ours\).*#7c3aed.*Ideal thermostat \(ours\)/);
      assert.match(hover("sion"), /TRV reference \(ours\).*Ideal thermostat cut \(ours\)/);
      const metrics = get("#validation-sion-metrics").innerHTML;
      assert.ok(metrics.includes(mode === "fig9_1h_cut_2h_rest"
        ? "α=0.25: 1.24× · α=1.0: 1.38× · Sion: 1.73×"
        : "α=0.25: 1.12× · α=1.0: 1.25× · Sion: 1.89×"));
      assert.match(metrics, /Original-peak shed.*Full event \+ recovery max/);
    }
    if (mode === "hp") {
      assert.match(hover("ekz"), /Single-family heat pumps \(ours\).*Multi-family heat pumps \(ours\)/);
      assert.match(get("#validation-ekz-metrics").innerHTML, /2\.307 vs 2\.644 \(−12\.8%\).*0\.841 vs 0\.547 \(\+53\.7%\)/);
      assert.match(get("#validation-ekz-note").textContent, /interval starts.*each EKZ meter equally.*2\.8144.*0\.6933/);
    } else if (card === "ekz") {
      const day = get("#validation-ekz-day");
      for (const value of ["weekday", "weekend", "all"]) {
        day.value = value;
        day.events.change();
        assert.match(hover("ekz"), /apartment electricity \(ours\)/);
        check();
      }
      day.value = "weekday";
      day.events.change();
    }
    checkStageNames();
    check();
  }
}
buttons.ekz[0].events.click();
get("#validation-ekz-day").value = "weekend";
get("#validation-ekz-day").events.change();
assert.match(get("#validation-ekz-metrics").innerHTML, /31\.1% vs 24\.6%/);
assert.match(get("#validation-ekz-metrics").innerHTML, /individual-dwelling quantiles.*2024 · 964 \/ 1,165 \/ 1,581 \/ 1,750 \/ 2,801/);
assert.match(get("#validation-sion-note").textContent, /similar weather as the reference.*14 days before the trial/);
assert.match(get("#validation-pv-note").textContent, /earliest installation date/);
assert.match(get("#validation-cooling").innerHTML, /Free-running \(no cooling or summer heating\) \(ours\).*0\.000.*0\.0/);
assert.match(get("#validation-cooling-note").textContent, /55\.4%.*12\.3%/);
languages[0].events.click();
assert.match(get("#validation-heating-legend").innerHTML, /模型设计供暖功率（本模型，−4\.3°C 工况）/);
assert.match(get("#validation-ekz-note").textContent, /16 户试点家庭的 21 天工作日用电曲线循环拼接/);
assert.match(hover("sion"), /理想温控器停机曲线（本模型）/);
languages[1].events.click();
assert.equal(document.documentElement.lang, "en");
hover("sion");
check();
"""
    proc = subprocess.run([node, "-e", script, str(dash.ASSETS_DIR / "app.js")],
                          input=json.dumps(summary), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
