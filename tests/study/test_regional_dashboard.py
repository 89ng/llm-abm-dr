from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import subprocess
from html import escape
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
    assert "overview_compare" not in core
    assert not (out / "data/scenario_2pct_wfh.json").exists()
    assert not (out / "data/inspectors_2pct_wfh").exists()
    if with_validation:
        assert core["baseline_2024"]["year"] == 2024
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
        assert core["baseline_2024"] is None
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
            for node, data in zip(nodes, graph["nodes"]):
                geometry = node.find("mxGeometry")
                assert [int(geometry.get(dim)) for dim in ("x", "y", "width", "height")] == [
                    data["x"], data["y"], 236, 70,
                ]
                assert data["w"] == 236 and data["h"] == 70 and len(data["detail"]) <= 2
                assert node.get("value") == "<br>".join([
                    f"<b>{escape(data['title'][i])}</b>", *(escape(line[i]) for line in data["detail"]),
                ])
            assert len(edges) == len(graph["edges"])
            for edge, data in zip(edges, graph["edges"]):
                assert (edge.get("source"), edge.get("target")) == (data["source"], data["target"])
                style = dict(part.split("=") for part in edge.get("style").strip(";").split(";"))
                for attr, port in (("exit", data["exit"]), ("entry", data["entry"])):
                    assert tuple(float(style[f"{attr}{axis}"]) for axis in "XY") == dash.PORTS[port]

    insp = json.loads((out / "data" / "inspectors" / "EG1.json").read_text(encoding="utf-8"))
    assert insp["egid"] == "EG1"
    assert insp["tier"] == "primary"
    assert insp["meta"]["era"] == ">2010"
    assert insp["weeks"]["winter"]["arms"]["baseline"]["heat_th_kw"] == [4.5, 2.0]
    assert insp["weeks"]["summer"]["arms"]["direct_2h_staggered"]["cool_th_kw"] == [3.5, 1.0]

    if not with_validation:
        custom = tmp_path / "alternate.json"
        custom.write_text(json.dumps({**sample_bundle, "meta": {"scenario": "alternate"}}))
        first_inspector = out / "data/inspectors/EG1.json"
        original = first_inspector.read_bytes(), first_inspector.stat().st_mtime_ns
        dash.build_dashboard(src, out, tmp_path / "missing.geojson", thermal_map_json=thermal, scenario2_json=custom)
        assert (first_inspector.read_bytes(), first_inspector.stat().st_mtime_ns) == original
        rebuilt = json.loads((out / "data/core.json").read_text())
        assert rebuilt["overview_compare"]["meta"]["scenario"] == "alternate"
        assert (out / "data/inspectors_2pct_wfh/EG1.json").is_file()


def test_method_workflow_uses_production_stratifiers_and_expands_only_in_report():
    graphs = dash._method_flowcharts()
    nodes = {node["id"]: node for node in graphs["dr"]["nodes"]}
    assert set(nodes) == {"weather", "survey", "replay", "stock", "sample", "engine", "arms", "report"}
    assert {tuple(edge[k] for k in ("source", "target", "exit", "entry")) for edge in graphs["dr"]["edges"]} == {
        ("stock", "sample", "right", "left"), ("sample", "engine", "right", "left"),
        ("engine", "arms", "right", "left"), ("arms", "report", "bottom", "top"),
        *((source, "engine", "bottom", "top") for source in ("weather", "survey", "replay")),
    }
    for language in (0, 1):
        mentions = []
        for page, graph in graphs.items():
            for node in graph["nodes"]:
                lines = [node["title"][language], *(line[language] for line in node["detail"])]
                if re.search(r"Horvitz|\bHT\b|πₕ|wₕ", " ".join(lines)):
                    mentions.append((page, node["id"]))
        assert mentions == [("dr", "report")]
    assert nodes["sample"]["detail"] == [
        ("480 栋 · 供暖系统 · 住宅规模", "480 buildings · heating · size class"),
        ("新建或既有 · 有无屋顶光伏", "New/existing · with/without PV"),
    ]
    assert nodes["stock"]["detail"][-1] == ("32,145 栋 · 151,291 户", "32,145 buildings · 151,291 homes")
    assert nodes["report"]["detail"][-1] == ("250 m 网格估算", "250 m grid estimates")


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


_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")


class DashboardMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.stack = []
        self.untranslated = []
        self.ablation = None
        self.controls = {}
        self.text = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "button":
            group = next((parent["id"] for _, parent in reversed(self.stack)
                          if "id" in parent and "seg-ctrl" in parent.get("class", "").split()), None)
            if group:
                self.controls.setdefault(group, []).append(attrs)
        if attrs.get("id") == "validation-ablation":
            self.ablation = next((attrs for tag, attrs in reversed(self.stack) if tag == "details"), None)
        if tag not in {"meta", "link", "input", "br", "hr", "img"}:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        assert self.stack.pop()[0] == tag

    def handle_data(self, data):
        if self.stack and data.strip():
            parent = self.stack[-1][1]
            self.text[id(parent)] = self.text.get(id(parent), "") + data
        if _HAN.search(data) and not any("data-i18n" in attrs or "data-i18n-html" in attrs
                                        for _, attrs in self.stack):
            self.untranslated.append(data)


def test_project_chapter_order_and_sticky_controls():
    html = (dash.ASSETS_DIR / "index.html").read_text()
    overview = html.split('id="layer-project-overview"', 1)[1].split('id="metric-popover"', 1)[0]
    assert overview.index('id="po-intro"') < overview.index('id="po-tree"') < overview.index('id="po-matrix"')
    assert "project-factors" not in overview
    chapters = re.findall(r'<section class="po-chapter" id="([^"]+)".*?>(.*?)</section>', overview, re.S)
    assert [key for key, _ in chapters] == ["po-technology", "po-energy", "po-water"]
    assert overview.index('id="po-matrix"') < overview.index('id="po-technology"')
    for (_, chapter), (title, left, swap, right, body) in zip(chapters, [
        ("Technology Diffusion", "tech-ctx-left", "tech-ctx-swap", "tech-ctx-right", "tech-maps"),
        ("Energy System &amp; Demand Response", "po-pair-a", "po-pair-swap", "po-pair-b", "po-cards"),
        ("Water System", "water-pair-a", "water-pair-swap", "water-pair-b", "water-summary"),
    ], strict=True):
        header, content = chapter.split("</header>")
        assert '<header class="chapter-sticky-bar">' in header and 'class="chapter-number"' in header
        assert "<h2 " in header and title in header and f'id="{body}"' in content
        assert re.findall(r'<(?:select|button) [^>]*?id="([^"]+)"', header) == [left, swap, right]
    css = (dash.ASSETS_DIR / "styles.css").read_text()
    bar = re.search(r"\.chapter-sticky-bar\s*\{([^}]+)", css)[1]
    assert "position: sticky" in bar and "top: var(--topbar-h, 112px)" in bar and "z-index: 20" in bar


def test_bilingual_dashboard_assets():
    assets = DashboardMarkup()
    assets.feed((dash.ASSETS_DIR / "index.html").read_text(encoding="utf-8"))
    tabs = [attrs for _, attrs in assets.tags if attrs.get("role") == "tab"]
    assert [(attrs["data-layer"], attrs["data-i18n"]) for attrs in tabs] == [
        ("project-overview", "01 Project Overview"), ("summary", "02 Summary"), ("spatial", "03 Spatial Map"),
        ("temporal", "04 Profiles & Equity"), ("inspector", "05 Building Inspector"), ("overview", "Legacy Overview"),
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
    options = {attrs["value"]: attrs for tag, attrs in assets.tags if tag == "option"}
    for key, zh, en in [
        ("1pct_base", "1% 低增长 · 常规作息（TMYx）", "1% Low Growth · Routine (TMYx)"),
        ("2pct_wfh", "2% 高增长 · 扩大 WFH（CH2025 GWL 2.5）", "2% High Growth · Expanded WFH (CH2025 GWL 2.5)"),
        ("summer_peak_shed_kw", "夏季错峰热泵制冷削峰 · 17–20h 均值 (kWₑ/网格)",
         "Summer staggered HP cooling shed · 17–20h mean (kW_e/grid)"),
        ("summer_overheat_28_staggered_kh_per_dw_day", "夏季错峰在室过热 >28°C (K·h/户·日)",
         "Summer staggered overheating >28°C (K·h/dw·d)"),
    ]:
        assert assets.text[id(options[key])] == zh
        assert options[key]["data-i18n"] == en
    assert "summer_overheat_28_kh_per_dw_day" in options
    translated_attrs = {"aria-label": "data-i18n-aria", "placeholder": "data-i18n-placeholder"}
    for _, attrs in assets.tags:
        for name, value in attrs.items():
            if name.startswith("data-i18n"):
                assert value and not _HAN.search(value)
            elif value and _HAN.search(value):
                assert translated_attrs.get(name) in attrs, (name, value)
    assert any(attrs.get("data-i18n-html") for _, attrs in assets.tags)
    assert all(not attrs.get(attr, "").startswith(("https:", "http:", "//"))
               for _, attrs in assets.tags for attr in ("src", "href"))
    css = (dash.ASSETS_DIR / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\.validation-sources a\s*\{[^}]*color:\s*#1d4ed8;[^}]*text-decoration:\s*underline;"
                     r"[^}]*text-underline-offset:\s*2px;", css)


_DASHBOARD_DOM = r"""
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.style = {setProperty(name, value) { this[name] = value; }};
    this.events = {};
    this.clientWidth = 640;
    this.clientHeight = 244;
    this.classList = {
      toggle: (name, on) => {
        const classes = new Set((this.className || "").split(" ").filter(Boolean));
        if (on) classes.add(name); else classes.delete(name);
        this.className = [...classes].join(" ");
      },
      add: (name) => this.classList.toggle(name, true),
      remove: (name) => this.classList.toggle(name, false),
      contains: (name) => (this.className || "").split(" ").includes(name),
    };
  }
  set innerHTML(value) { this.html = value; this.textContent = ""; this.children = []; }
  get innerHTML() { return this.html || ""; }
  setAttribute(key, value) {
    this.attrs[key] = value;
    if (key === "class") this.className = value;
  }
  getAttribute(key) { return this.attrs[key]; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.append(node); }
  replaceChildren(...nodes) { this.innerHTML = ""; this.children = nodes; }
  querySelector(selector) {
    const match = selector.match(/^\[([^=]+)="([^"]+)"\]$/);
    return descendants(this).find((child) => match ? child.attrs[match[1]] === match[2]
      : "." + child.className === selector);
  }
  querySelectorAll(selector) {
    if (selector === ".flow-node text") {
      return this.children.filter((node) => node.className === "flow-node")
        .flatMap((node) => node.children.filter((child) => child.tag === "text"));
    }
    return [];
  }
  getComputedTextLength() { return +this.attrs.textLength || (this.textContent || "").length * 8; }
  addEventListener(name, callback) { this.events[name] = callback; }
  getBoundingClientRect() { return {left: 0, top: 0, width: this.clientWidth, height: this.clientHeight}; }
  getContext() { return new Proxy({measureText: (value) => ({width: value.length * 6})}, { get: (ctx, key) => ctx[key] ?? (() => {}) }); }
  focus() { this.events.focus?.(); }
}
const descendants = (node) => node.children.flatMap((child) => [child, ...descendants(child)]);
const nodes = new Map();
const get = (id) => {
  if (!nodes.has(id)) nodes.set(id, new Element(id));
  return nodes.get(id);
};
const legendText = (legend) => legend.children.map((entry) => entry.children[1].textContent).join(" · ");
const legendMatches = (legend, chart, types) => {
  const plot = descendants(chart);
  assert.equal(legend.children.length, types.length, legend.tag);
  legend.children.forEach((entry, i) => {
    const [swatch, label] = entry.children;
    assert.ok(label.textContent);
    assert.equal(swatch.tag, "svg");
    assert.deepEqual(swatch.attrs, {class: "sw-svg", viewBox: "0 0 32 14", "aria-hidden": "true", focusable: "false"});
    const [rect, path] = swatch.children;
    const type = types[i];
    const line = type === "line" ? rect : path;
    if (type !== "line") {
      assert.equal(rect.tag, "rect");
      const sizes = {area: ["2", "4", "28", "8"], bar: ["10", "2", "12", "10"], window: ["2", "2", "28", "10"]};
      assert.deepEqual(["x", "y", "width", "height"].map((key) => rect.attrs[key]), sizes[type]);
      assert.ok(plot.some((mark) => ["rect", "polygon", "path"].includes(mark.tag) && mark.attrs.fill === rect.attrs.fill), rect.attrs.fill);
    }
    if (line) {
      assert.equal(line.tag, "path");
      assert.equal(line.attrs.d, type === "line" ? "M2 7 H30" : "M2 4 H30");
      const keys = ["stroke", "stroke-width", "stroke-dasharray", "stroke-linecap"];
      assert.ok(line.attrs.stroke && line.attrs["stroke-width"]);
      assert.ok(plot.some((mark) => ["polyline", "path", "line"].includes(mark.tag)
        && keys.every((key) => mark.attrs[key] === line.attrs[key])), JSON.stringify(line.attrs));
    }
  });
};
"""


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
""" + _DASHBOARD_DOM + r"""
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
      legendMatches(get("#validation-meter-legend"), get("#validation-meter-chart"), Array(mode === "gas" ? 1 : 3).fill("bar"));
      assert.ok(descendants(get("#validation-meter-chart")).some((mark) => mark.attrs["data-axis"] === "left"
        && mark.textContent === (mode === "gas" ? "Fuel (GWh)" : "Electricity (GWhₑ)")));
    }
    if (mode === "electricity") {
      assert.match(get("#validation-meter-guide").textContent, /How to read \(left to right\).*"Ours total"/);
      assert.match(legendText(get("#validation-meter-legend")), /Common areas.*Electric hot water.*Mixed-use housing/);
    }
    if (mode === "gas") {
      assert.match(get("#validation-meter-note").textContent, /500\.0 GWh of fuel, excluding Lutry/);
      assert.match(get("#validation-meter-note").textContent, /\+118\.78%, \+153\.71% and \+179\.99%/);
      assert.match(get("#validation-meter-note").textContent, /principal customer.*non-household accounts/);
      assert.match(JSON.stringify(get("#validation-meter-chart")), /Vaud RegEner · 500\.0/);
    }
    if (mode === "eui") {
      const legend = legendText(get("#validation-heating-legend"));
      assert.match(legend, /2024 weather run \(ours\).*2050 simulation \(ours\)/);
      legendMatches(get("#validation-heating-legend"), get("#validation-heating-chart"), ["bar", "bar", "bar", "bar", "line"]);
      assert.ok(descendants(get("#validation-heating-chart")).some((mark) => mark.textContent === "kWhₜₕ/(m²·yr)" && mark.attrs["data-axis"] === "left"));
    }
    if (mode === "peak") {
      const legend = legendText(get("#validation-heating-legend"));
      const chart = get("#validation-heating-chart").children[0];
      const fills = new Set(chart.children.filter((node) => node.tag === "rect").map((node) => node.attrs.fill));
      for (const fill of ["#6d28d9", "#be123c", "#f1f0ed"]) assert.ok(fills.has(fill));
      assert.ok(chart.children.some((node) => node.attrs.stroke === "#334155" && node.attrs["stroke-dasharray"] === "4 4"
        && node.attrs["stroke-width"] === "1"));
      legendMatches(get("#validation-heating-legend"), chart, ["bar", "bar", "bar", "bar", "line", "window"]);
      assert.ok(chart.children.some((mark) => mark.textContent === "Wₜₕ/m²" && mark.attrs["data-axis"] === "left"));
      assert.match(legend, /Design heating power \(ours, −4\.3°C\).*Cold-day peak \(ours, <2°C\)/);
      assert.match(legend, /QBuildings median \(42\.8 Wₜₕ\/m²\).*SIA 384\/2 typical range \(25–70 Wₜₕ\/m²\)/);
    }
    if (card === "sion") {
      const legend = get("#validation-sion-legend");
      assert.match(legendText(legend), /Sion 73-home field test · reference day.*TRV cut \(ours\).*Ideal thermostat cut \(ours\)/);
      legendMatches(legend, get("#validation-sion-chart"), [...Array(6).fill("line"), "window"]);
      assert.match(hover("sion"), /TRV reference \(ours\).*Ideal thermostat cut \(ours\)/);
      const metrics = get("#validation-sion-metrics").innerHTML;
      assert.ok(metrics.includes(mode === "fig9_1h_cut_2h_rest"
        ? "α=0.25: 1.24× · α=1.0: 1.38× · Sion: 1.73×"
        : "α=0.25: 1.12× · α=1.0: 1.25× · Sion: 1.89×"));
      assert.match(metrics, /Original-peak shed.*Full event \+ recovery max/);
    }
    if (card === "ekz") legendMatches(get("#validation-ekz-legend"), get("#validation-ekz-chart"), Array(mode === "hp" ? 4 : 2).fill("line"));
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
assert.match(legendText(get("#validation-heating-legend")), /模型设计供暖功率（本模型，−4\.3°C 工况）/);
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


def test_m3_control_and_staggered_table_copy():
    assets = DashboardMarkup()
    assets.feed((dash.ASSETS_DIR / "index.html").read_text(encoding="utf-8"))
    elements = {attrs["id"]: attrs for _, attrs in assets.tags if "id" in attrs}
    expected = [
        ("method-nonhvac-basis-tabs", "显示方式", "Display basis", "stacked", [
            ("stacked", "基础负荷上叠加", "Stacked on baseload"), ("wet_only", "仅看湿家电", "Wet appliances only"),
        ]),
        ("method-nonhvac-mode-tabs", "响应模式", "DR mode", "direct", [
            ("voluntary", "自愿", "Voluntary"), ("direct", "强制直控", "Direct"), ("both", "共同显示", "Both"),
        ]),
        ("method-day-mode-tabs", "暖通响应模式", "HVAC DR mode", "direct_2h_staggered", [
            ("voluntary_dual", "自愿", "Voluntary"), ("direct_2h_sync", "2h 强制", "Direct 2h"),
            ("direct_2h_staggered", "2h 错峰", "Staggered 2h"), ("direct_5h", "5h 强制", "Direct 5h"),
            ("all", "共同显示", "All"),
        ]),
    ]
    for group, zh, en, default, buttons in expected:
        assert [elements[group][key] for key in ("role", "aria-label", "data-i18n-aria")] == ["group", zh, en]
        assert any(attrs.get("data-i18n") == en and assets.text[id(attrs)] == zh for tag, attrs in assets.tags if tag == "span")
        assert [(attrs["data-value"], assets.text[id(attrs)], attrs["data-i18n"])
                for attrs in assets.controls[group]] == buttons
        for attrs in assets.controls[group]:
            active = attrs["data-value"] == default
            assert attrs["type"] == "button"
            assert (attrs["aria-pressed"] == "true") == ("active" in attrs["class"].split()) == active
    assert elements["method-nonhvac-caption"]["aria-live"] == "polite"
    cell = next(attrs for tag, attrs in assets.tags if tag == "td" and attrs.get("data-i18n", "").startswith("Buildings are split"))
    assert cell["data-i18n"] == ("Buildings are split into three equal groups, each off for two hours: "
                                "17:00–19:00, 17:30–19:30, or 18:00–20:00. Each group can restart half an hour "
                                "after the previous one, spreading the rise in citywide demand.")
    assert assets.text[id(cell)] == "建筑按栋数均分为三组，分别在 17:00–19:00、17:30–19:30 和 18:00–20:00 停机。三组间隔半小时恢复运行，减缓了全城用电负荷的骤升。"
    guide = next(attrs for tag, attrs in assets.tags if tag == "dd" and attrs.get("data-i18n", "").startswith("City totals weight"))
    for string in (guide["data-i18n"], assets.text[id(guide)]):
        assert all(token in string for token in ("wₕ = 1/πₕ", "480", "32,145", "151,291", "147,128", "250 m"))


@pytest.fixture(scope="module")
def built_dashboard(tmp_path_factory):
    # Either published directory may hold schema v2. Exercise the legacy builder
    # in isolation, including its writes to the input directory's diagrams folder.
    source = dash.REPO_ROOT / dash.DEFAULT_INPUT
    if not source.is_file():
        pytest.skip("Requires the local frozen study")
    study = tmp_path_factory.mktemp("legacy-study")
    for name in (source.name, "scenario_2pct_wfh", "validation_report.json", "baseline_ablation.json"):
        (study / name).symlink_to(source.parent / name)
    output = study / "dashboard"
    dash.build_dashboard(study / source.name, output)
    return output


_STUDY_HARNESS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const markup = JSON.parse(fs.readFileSync(0, "utf8"));
const output = process.argv[2];
const source = fs.readFileSync(process.argv[1], "utf8").replace(
  /\binit\(\);\s*\}\)\(\);\s*$/,
  "globalThis.view = { state, setupLanguage, setupControls, renderActiveLayer, renderInspectorDetail, indexScenarioBuildings, loadAndRenderInspector, locationGroups, init, portal, getSpatialGrids, spatialSpecs, cellKey };\n})();"
);
""" + _DASHBOARD_DOM + r"""
const controls = Object.fromEntries(Object.entries(markup.controls).map(([group, buttons]) => [
  group, buttons.map(({ attrs, text }, i) => {
    const button = get(`#${group} button ${i}`);
    button.textContent = text;
    for (const [key, value] of Object.entries(attrs)) {
      button.setAttribute(key, value);
      if (key.startsWith("data-")) button.dataset[key.slice(5)] = value;
    }
    return button;
  }),
]));
const languages = (markup.public ? [] : ["zh", "en"]).map((lang) => {
  const button = get("#lang-" + lang);
  button.dataset.lang = lang;
  return button;
});
const tabs = markup.tabs.map((layer) => {
  const tab = get("#tab-" + layer);
  tab.dataset.layer = layer;
  return tab;
});
const localizedGroups = markup.groups.map((attrs) => {
  const group = get("#" + attrs.id);
  group.setAttribute("aria-label", attrs["aria-label"]);
  group.setAttribute("data-i18n-aria", attrs["data-i18n-aria"]);
  return group;
});
let locationTableHtml;
let locationButtons = [];
let locationSubrows = [];
const readLocationControls = () => {
  const html = get("#table-equity").innerHTML;
  if (html === locationTableHtml) return;
  locationTableHtml = html;
  locationButtons = [...html.matchAll(/data-location-toggle="([^"]+)" aria-expanded="([^"]+)"/g)].map(([, tier, expanded]) => {
    const btn = new Element("button");
    btn.dataset.locationToggle = tier;
    btn.setAttribute("aria-expanded", expanded);
    return btn;
  });
  locationSubrows = [...html.matchAll(/data-location-parent="([^"]+)"( hidden)?/g)].map(([, tier, hidden]) => {
    const row = new Element("tr");
    row.dataset.locationParent = tier;
    row.hidden = Boolean(hidden);
    return row;
  });
};
const translatedText = (markup.staticText || []).map(([zh, en], i) => {
  const node = get("#copy-" + i);
  node.textContent = zh;
  node.setAttribute("data-i18n", en);
  return node;
});
const layerIds = markup.public ? markup.ids.filter(id => id.startsWith("layer-")) : tabs.map(tab => "layer-" + tab.dataset.layer);
const layers = layerIds.map((id) => {
  const node = get("#" + id);
  node.id = id;
  return node;
});
const windowEvents = {};
get(".topbar").offsetHeight = 117;
get("#flt-search").value = "";
const select = get("#ctrl-thermal-layer");
select.selectedOptions = [{textContent: "H/A"}];
get("#validation-ekz-day").value = "weekday";
if (markup.public) get("html").className = "portal public";
const document = {
  documentElement: get("html"),
  querySelector: (selector) => {
    if (markup.public && /^#[\w-]+$/.test(selector) && !markup.ids.includes(selector.slice(1))) return null;
    const button = selector.match(/^#([^ ]+) \[data-value="([^"]+)"\]$/);
    return button ? controls[button[1]].find((entry) => entry.dataset.value === button[2]) : get(selector);
  },
  querySelectorAll: (selector) => {
    if (selector.startsWith("#table-equity [data-location-")) {
      readLocationControls();
      if (selector === "#table-equity [data-location-toggle]") return locationButtons;
      const tier = selector.match(/data-location-parent="([^"]+)"/)?.[1];
      return locationSubrows.filter((row) => row.dataset.locationParent === tier);
    }
    if (selector === "#lang-switch .seg-btn") return languages;
    if (selector === ".tab-btn") return tabs;
    if (selector === ".layer") return layers;
    if (selector === "[data-i18n]") return [...Object.values(controls).flat(), ...translatedText];
    if (selector === "[data-i18n-aria]") return localizedGroups;
    if (selector === ".chart-tooltip, .map-tooltip") return [...nodes.values()].flatMap(descendants)
      .filter((node) => node.className === "chart-tooltip" || node.className === "map-tooltip");
    return controls[selector.match(/^#([^ ]+) \.seg-btn$/)?.[1]] || [];
  },
  createElement: (tag) => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  getElementById: (id) => get("#" + id),
};
const requests = [];
let respond = async (url) => ({
  ok: true, json: async () => JSON.parse(fs.readFileSync(path.join(output, url), "utf8")),
});
const sandbox = {document, URL, fetch: (url) => {
  requests.push(url);
  return respond(url);
}, window: {
  location: {href: "http://localhost/?lang=zh"}, history: {replaceState: () => {}}, scrollTo: () => {},
  innerWidth: 1440, innerHeight: 900,
  matchMedia: () => ({addEventListener: (_, callback) => { windowEvents.treeResize = callback; }}),
  ResizeObserver: class { constructor(callback) { windowEvents.resizeHeader = callback; } observe() {} },
  addEventListener: (name, handler) => { windowEvents[name] = handler; },
}};
vm.runInNewContext(source, sandbox);
const { state, setupLanguage, setupControls, renderActiveLayer, renderInspectorDetail,
  indexScenarioBuildings, loadAndRenderInspector, locationGroups } = sandbox.view;
const {init, portal, getSpatialGrids, spatialSpecs, cellKey} = sandbox.view;
if (!markup.portal) {
  state.core = JSON.parse(fs.readFileSync(path.join(output, "data", "core.json"), "utf8"));
  setupLanguage();
  setupControls();
  indexScenarioBuildings();
}
const clickTab = (layer) => get("#tab-" + layer).events.click();
const buttons = (group) => controls[group];
const click = (group, value, key = "value") => {
  const button = buttons(group).find((btn) => btn.dataset[key] === value);
  button.events.click();
  return button;
};
const pressed = (group, value, key = "value") => {
  for (const button of buttons(group)) {
    const active = button.dataset[key] === value;
    assert.equal(button.classList.contains("active"), active);
    assert.equal(button.attrs["aria-pressed"], String(active));
  }
};
const chart = (id) => descendants(get("#" + id)).find((n) => n.tag === "svg");
const marks = (svg, tag) => svg.children.filter((n) => n.tag === tag);
const hover = (id, slot = 20) => {
  const svg = chart(id);
  const hit = svg.children.find((n) => n.events.pointermove);
  const [,,, height] = svg.attrs.viewBox.split(" ").map(Number);
  const x = +hit.attrs.x + +hit.attrs.width * slot / 96;
  hit.events.pointermove({clientX: x, clientY: height / 2});
  return get("#" + id).querySelector(".chart-tooltip").innerHTML;
};
const close = (a, b, epsilon = 1e-7) => assert.ok(Math.abs(a - b) <= epsilon, `${a} ≠ ${b}`);
const noHan = () => {
  const visible = (node) => [node.textContent, node.innerHTML, ...Object.entries(node.attrs)
    .filter(([key]) => !key.startsWith("data-")).map(([, value]) => value), ...node.children.flatMap(visible)];
  for (const [id, node] of nodes) {
    const leaked = visible(node).filter((text) => /\p{Script=Han}/u.test(text));
    assert.deepEqual(leaked, [], id + " " + leaked.join(" ").slice(0, 240));
  }
};
"""


def run_study_harness(node, built_dashboard, script, *, portal=False, public=False):
    source = built_dashboard if public else dash.ASSETS_DIR
    assets = DashboardMarkup()
    assets.feed((source / "index.html").read_text(encoding="utf-8"))
    markup = {
        "controls": {key: [{"attrs": attrs, "text": assets.text[id(attrs)]} for attrs in buttons]
                     for key, buttons in assets.controls.items()},
        "groups": [attrs for _, attrs in assets.tags if attrs.get("id") in assets.controls and "data-i18n-aria" in attrs],
        "tabs": [attrs["data-layer"] for _, attrs in assets.tags if attrs.get("role") == "tab"],
    }
    if public:
        markup["public"] = True
        markup["ids"] = [attrs["id"] for _, attrs in assets.tags if "id" in attrs]
    if portal:
        markup["portal"] = True
        markup["staticText"] = [(assets.text.get(id(attrs), ""), attrs["data-i18n"])
                                for _, attrs in assets.tags if "data-i18n" in attrs]
        markup["controls"].update({"po-" + key: buttons for key, buttons in markup["controls"].items()
                                   if key.startswith("comparison-")})
    proc = subprocess.run([node, "-e", _STUDY_HARNESS + script, str(source / "app.js"), str(built_dashboard)],
                          input=json.dumps(markup), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_m3_renders_all_controls_and_preserves_selection(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
const demo = state.core.method_reference.single_day_demo;
const tick = (id, value) => assert.ok(chart(id).children.some((n) => n.tag === "text" && n.textContent === value));
clickTab("method-dr");
tick("method-day-chart", "150");
tick("method-nonhvac-chart", "80");
click("method-day-tabs", "summer");
tick("method-day-chart", "250");
click("method-nonhvac-basis-tabs", "wet_only");
tick("method-nonhvac-chart", "30");
click("method-day-tabs", "winter");
click("method-nonhvac-basis-tabs", "stacked");
const weather = (i) => `2025-04-20T${String(Math.floor(i / 4)).padStart(2, "0")}:${String(i % 4 * 15).padStart(2, "0")}`;
const dry = Array.from({length: 96}, (_, i) => 16 + i * 0.43);
const data = (base, increment) => {
  const wet = dry.map((_, i) => base + increment * i);
  return {base_dry_mw: dry, wet_mw: wet, non_hvac_mw: dry.map((value, i) => value + wet[i])};
};
demo.non_hvac_day = {date: "2025-04-20", timestamps: dry.map((_, i) => weather(i)), arms: {
  baseline: data(3, 0.09), voluntary_dual: data(5, 0.10), direct_2h_staggered: data(2, 0.23),
}};
const arms = Object.keys(demo.winter_day.arms);
demo.winter_day.arms.direct_5h.hp_elec_mw = dry.map(() => 210);
demo.summer_day.arms.direct_5h.cool_elec_mw = dry.map(() => 270);
const hvac = "method-day-chart", wet = "method-nonhvac-chart", survey = "method-survey-wet";
clickTab("method-nonhvac");
clickTab("method-dr");
click("method-wet-tabs", "SFH");
const checkWet = (basis, mode, english) => {
  const svg = chart(wet);
  const stacked = basis === "stacked";
  const max = stacked ? 100 : 30;
  const legend = get("#method-nonhvac-legend");
  const areas = marks(svg, "polygon");
  const curves = marks(svg, "polyline");
  const base = demo.non_hvac_day.arms.baseline;
  const from = 44, span = 575, zero = 251, height = 223;
  const testCurve = (points, input) => {
    points.forEach(([x, y], i) => {
      close(x, from + span * i / 96, 0.0051);
      close(y, zero - input[Math.min(i, 95)] * height / max, 0.0051);
    });
  };
  const coords = (shape) => shape.attrs.points.split(" ").map((pair) => pair.split(",").map(Number));
  assert.equal(areas.length, stacked ? 2 : 1);
  assert.equal(curves.length, (stacked ? 3 : 2) + Number(mode === "both"));
  const band = areas.at(-1);
  const points = coords(band);
  assert.equal(points.length, 194);
  testCurve(points.slice(0, 97), stacked ? base.non_hvac_mw : base.wet_mw);
  testCurve(points.slice(97).reverse(), stacked ? dry : dry.map(() => 0));
  if (stacked) {
    testCurve(coords(areas[0]).slice(0, 97), dry);
    testCurve(coords(areas[0]).slice(97).reverse(), dry.map(() => 0));
    assert.equal(areas[0].attrs.fill, "#CFD8E1");
  }
  assert.equal(band.attrs.fill, "#9AC4DF");
  assert.equal(curves.at(-1).attrs.stroke, "#1D4E73");
  assert.equal(curves.at(-1).attrs["stroke-dasharray"], "5 4");
  assert.equal(curves.at(-1).attrs["stroke-width"], "1.8");
  const windowRects = marks(svg, "rect").slice(0, 2);
  for (const [i, start, end, fill] of [[0, 40, 60, "#faf3de"], [1, 68, 88, "#f8ece7"]]) {
    assert.equal(windowRects[i].attrs.fill, fill);
    close(+windowRects[i].attrs.x, from + span * start / 96);
    close(+windowRects[i].attrs.width, span * (end - start) / 96);
  }
  assert.ok(svg.children.indexOf(windowRects[1]) < svg.children.indexOf(areas[0]));
  assert.ok(svg.children.indexOf(band) < svg.children.findIndex((n) => n.attrs.stroke === "rgba(20, 48, 52, 0.14)"));
  assert.ok(svg.children.findIndex((n) => n.attrs.stroke === "rgba(20, 48, 52, 0.14)") < svg.children.indexOf(curves[0]));
  legendMatches(legend, svg, [...Array(areas.length).fill("area"), ...Array(mode === "both" ? 2 : 1).fill("line"), "window", "window"]);
  const tip = hover(wet);
  const caption = get("#method-nonhvac-caption").textContent;
  assert.match(caption, /^2025-04-20/);
  assert.ok(caption.includes(stacked ? (english ? "same baseload" : "同一基础负荷") : (english ? "plotted from zero" : "从零绘制")));
  for (const [option, arm, stroke, dash, width, cap, name] of [
    ["voluntary", "voluntary_dual", "#127A4D", "2 3", "2", "round", english ? "Voluntary" : "自愿"],
    ["direct", "direct_2h_staggered", "#B54826", undefined, "2.2", undefined, english ? "Direct" : "强制直控"],
  ]) {
    const curve = curves.find((entry) => entry.attrs.stroke === stroke);
    const visible = mode === option || mode === "both";
    assert.equal(Boolean(curve), visible);
    assert.equal(legendText(legend).includes(name), visible);
    assert.equal(tip.includes(name), visible);
    if (visible) {
      const values = demo.non_hvac_day.arms[arm];
      assert.equal(curve.attrs["stroke-dasharray"], dash);
      assert.equal(curve.attrs["stroke-width"], width);
      assert.equal(curve.attrs["stroke-linecap"], cap);
      testCurve(coords(curve), stacked ? values.non_hvac_mw : values.wet_mw);
      assert.ok(tip.includes(`${values.wet_mw[20].toFixed(2)} MWₑ`));
      if (stacked) assert.ok(tip.includes(`${english ? "Total" : "总负荷"} ${values.non_hvac_mw[20].toFixed(2)} MWₑ`));
    }
  }
  assert.equal(tip.includes(english ? "Total" : "总负荷"), stacked);
};
for (const lang of ["zh", "en"]) {
  if (lang === "en") languages[1].events.click();
  const english = lang === "en";
  for (const season of ["winter", "summer"]) {
    const wetPlot = chart(wet);
    const surveyPlot = chart(survey);
    click("method-day-tabs", season);
    pressed("method-day-tabs", season);
    for (const mode of [...arms.slice(1), "all"]) {
      const button = click("method-day-mode-tabs", mode);
      pressed("method-day-mode-tabs", mode);
      const svg = chart(hvac), legend = get("#method-day-legend"), tip = hover(hvac);
      const curves = marks(svg, "polyline");
      assert.equal(curves.length, mode === "all" ? 6 : 3);
      assert.equal(marks(svg, "polygon")[0].attrs.fill, "#b87a1c29");
      assert.deepEqual(marks(svg, "rect").slice(0, 3).map((n) => n.attrs.fill), ["#faf3de", "#f5e4c0", "#f8ece7"]);
      assert.ok(marks(svg, "text").some((n) => n.textContent === (season === "winter" ? "250" : "300")));
      assert.ok(svg.attrs["aria-label"].includes(button.textContent));
      assert.ok(get("#method-day-caption").textContent.includes(button.textContent));
      assert.ok(tip.includes(english ? "No-DR Baseline" : "无干预基准"));
      legendMatches(legend, svg, [...Array(curves.length - 1).fill("line"), "area", "window", "window", "window"]);
      const styles = {baseline: ["#647279", "5 4", "1.7"], voluntary_dual: ["#1b8a5a", undefined, "2"],
        direct_2h_sync: ["#b54826", undefined, "2"], direct_2h_staggered: ["#40648c", undefined, "2"],
        direct_5h: ["#713348", undefined, "2"]};
      for (const [arm, [color, dash, width]] of Object.entries(styles)) {
        const curve = curves.find((node) => node.attrs.stroke === color);
        assert.equal(Boolean(curve), mode === "all" || arm === "baseline" || arm === mode);
        if (curve) assert.deepEqual([curve.attrs["stroke-dasharray"], curve.attrs["stroke-width"]], [dash, width]);
      }
      assert.equal(chart(wet), wetPlot);
      assert.equal(chart(survey), surveyPlot);
    }
  }
  for (const basis of ["stacked", "wet_only"]) {
    const hvacPlot = chart(hvac), surveyPlot = chart(survey);
    click("method-nonhvac-basis-tabs", basis);
    pressed("method-nonhvac-basis-tabs", basis);
    for (const mode of ["voluntary", "direct", "both"]) {
      click("method-nonhvac-mode-tabs", mode);
      pressed("method-nonhvac-mode-tabs", mode);
      checkWet(basis, mode, english);
      assert.equal(chart(hvac), hvacPlot);
      assert.equal(chart(survey), surveyPlot);
    }
  }
  if (english) noHan();
}
assert.equal(state.method.wetHousing, "SFH");
languages[0].events.click();
clickTab("method-nonhvac");
clickTab("method-dr");
windowEvents.resize();
pressed("method-day-tabs", "summer");
pressed("method-day-mode-tabs", "all");
pressed("method-nonhvac-basis-tabs", "wet_only");
pressed("method-nonhvac-mode-tabs", "both");
pressed("method-wet-tabs", "SFH");
checkWet("wet_only", "both", false);
assert.match(get("#method-day-caption").textContent, /共同显示/);
assert.match(chart(hvac).attrs["aria-label"], /共同显示/);
""")


def test_summary_axes_use_unscaled_values_for_every_week_and_language(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
const trade = "chart-overview-tradeoff", sens = "chart-overview-sensitivity";
const cold = "occupied_cold_dwelling_K_h_per_dwelling_day";
const hot = "occupied_hot_28_dwelling_K_h_per_dwelling_day";
const axes = (svg, side) => svg.children.filter((n) => n.attrs["data-axis"] === side);
const ticks = (svg, side) => svg.children.filter((n) => n.attrs["data-tick"] === side);
const groups = (svg) => svg.children.filter((n) => n.tag === "g");
const group = (svg, arm) => groups(svg).find((n) => n.attrs["data-arm"] === arm);
const bar = (g, id) => g.children.find((n) => n.attrs["data-series"] === id);
const setWeek = (week) => get("#ctrl-week").events.change({target: {value: week}});
const setArm = (arm) => get("#ctrl-arm").events.change({target: {value: arm}});
const tips = (id, g) => {
  g.events.focus();
  return get("#" + id).querySelector(".chart-tooltip").innerHTML;
};
const checkAxes = (id, titles, leftTicks, rightTicks, rightColor, lang) => {
  const svg = chart(id);
  assert.equal(svg.attrs.viewBox, id === trade ? "0 0 680 304" : "0 0 540 288");
  assert.equal(svg.style.minWidth, id === trade ? "600px" : "480px");
  const box = get("#" + id);
  assert.equal(box.children[0].children[0], svg);
  assert.equal(box.children[0].className, "chart-plot-scroll");
  assert.equal(box.children[2].className, "chart-tooltip");
  assert.deepEqual(axes(svg, "left").map((n) => n.textContent), titles.slice(0, 1));
  assert.deepEqual(ticks(svg, "left").map((n) => n.textContent), leftTicks);
  assert.equal(ticks(svg, "left")[0].attrs.x, "58");
  const legend = box.children[1];
  if (rightColor) {
    assert.deepEqual(axes(svg, "right").map((n) => n.textContent), titles.slice(1));
    assert.deepEqual(ticks(svg, "right").map((n) => n.textContent), rightTicks);
    assert.deepEqual(ticks(svg, "right").map((n) => n.attrs.y), ticks(svg, "left").map((n) => n.attrs.y));
    assert.equal(ticks(svg, "right")[0].attrs.x, String((id === trade ? 680 : 540) - 58));
    assert.equal(axes(svg, "right")[0].attrs.fill, rightColor);
    assert.ok(ticks(svg, "right").every((n) => n.attrs.fill === rightColor));
    assert.ok(svg.children.some((n) => n.tag === "line" && n.attrs.stroke === rightColor));
    const captions = legend.children.map((entry) => entry.children[1].textContent);
    const [left, right] = lang === "en" ? [" (Left axis)", " (Right axis)"] : [" (左轴)", " (右轴)"];
    assert.ok(captions.slice(0, -1).every((entry) => entry.endsWith(left)));
    assert.ok(captions.at(-1).endsWith(right));
  } else {
    assert.equal(axes(svg, "right").length + ticks(svg, "right").length, 0);
    assert.doesNotMatch(legendText(legend), /[LR](eft|ight) axis|[左右]轴/);
  }
  legendMatches(legend, svg, Array(legend.children.length).fill("bar"));
  return svg;
};
const kpi = (arm) => state.core.weeks[state.week].arms[arm].kpis;
const arm = "direct_5h";
const expected = {
  grid: ["0", "12.5", "25", "37.5", "50"], percent: ["0", "25", "50", "75", "100"],
  pv: ["0", "150", "300", "450", "600"], social: ["0", "1.25", "2.5", "3.75", "5"],
  alpha: ["0", "2", "4", "6", "8"], weekend: ["0", "50", "100", "150", "200"],
};
clickTab("summary");
for (const lang of ["zh", "en"]) {
  if (lang === "en") languages[1].events.click();
  const title = (zh, en) => lang === "en" ? en : zh;
  for (const week of ["winter", "spring", "summer"]) {
    setWeek(week);
    click("tradeoff-metric-tabs", "grid", "mode");
    pressed("tradeoff-metric-tabs", "grid", "mode");
    let svg = checkAxes(trade, [title("功率 (MWₑ)", "Power (MWₑ)")], expected.grid, [], null, lang);
    assert.ok(svg.children[0].attrs["data-selected"]);
    assert.ok(groups(svg).every((g) => g.attrs.tabindex === "0" && g.attrs.role === "button"));
    close(+bar(group(svg, arm), "rstPk").attrs.height, 224 * kpi(arm).HeatPump.restart_peak_mw_e / 50);

    click("tradeoff-metric-tabs", "pv", "mode");
    pressed("tradeoff-metric-tabs", "pv", "mode");
    svg = checkAxes(trade, [title("光伏消纳率 (%)", "PV share (%)"), title("新增消纳 ΔE (MWh)", "Added PV ΔE (MWh)")],
      expected.percent, expected.pv, "#b87a1c", lang);
    const pv = kpi(arm).pv_50;
    close(+bar(group(svg, arm), "regSc").attrs.height, 224 * pv.regional_self_consumption);
    close(+bar(group(svg, arm), "dE").attrs.height, 224 * pv.delta_E_reg_mwh / 600);
    assert.equal(bar(group(svg, "baseline"), "dE").attrs.height, "0");
    assert.ok(tips(trade, group(svg, arm)).includes(`${pv.delta_E_reg_mwh.toLocaleString("en-US", {maximumFractionDigits: 15})} MWh`));

    click("tradeoff-metric-tabs", "social", "mode");
    pressed("tradeoff-metric-tabs", "social", "mode");
    svg = checkAxes(trade, [title("意愿/容忍度违背率 (%)", "Willingness / tolerance conflicts (%)"),
      week === "summer" ? title("过热 >28°C (K·h/户·日)", "Overheating >28°C (K·h/dw·d)")
        : title("冷暴露 (K·h/户·日)", "Cold exposure (K·h/dw·d)")], expected.percent, expected.social, "#b54826", lang);
    assert.ok(groups(svg).every((entry) => entry.children.filter((n) => n.attrs["data-series"]).length === 2));
    close(+bar(group(svg, arm), "comf").attrs.height, 224 * kpi(arm).comfort.all[week === "summer" ? hot : cold] / 5);
    assert.equal(get("#" + trade).children[3].textContent, title("各机制的湿家电移峰电量（MWh）见下方对比表。",
      "The scorecard below gives wet-appliance energy shifted in MWh for every case."));
    assert.match(get("#overview-kpis").innerHTML, /MWh<\/strong>/);
    assert.match(get("#table-overview-scorecard").innerHTML, /MWh/);

    click("sens-tabs", "alpha", "sens");
    pressed("sens-tabs", "alpha", "sens");
    svg = checkAxes(sens, [title("冷暴露 (K·h/户·日)", "Cold exposure (K·h/dw·d)"),
      title("5h 重启峰值 (MWₑ)", "5h restart peak (MWₑ)")], expected.alpha, expected.grid, "#0b6e72", lang);
    const first = state.core.sensitivities.alpha_winter["0.0"].direct_5h;
    close(+bar(groups(svg)[0], "5h-cold").attrs.height, 208 * first.comfort.all[cold] / 8);
    close(+bar(groups(svg)[0], "restart").attrs.height, 208 * first.HeatPump.restart_peak_mw_e / 50);
    assert.ok(tips(sens, groups(svg)[0]).includes(`${first.HeatPump.restart_peak_mw_e} MWₑ`));

    click("sens-tabs", "weekend", "sens");
    pressed("sens-tabs", "weekend", "sens");
    svg = checkAxes(sens, [title("电量 (MWh)", "Energy (MWh)")], expected.weekend, [], null, lang);
    const w = state.core.sensitivities.weekend_spring.true.voluntary_dual.appliances;
    close(+bar(groups(svg)[0], "gain").attrs.height, 208 * w.daytime_regional_wet_pv_gain_kwh / 1000 / 200);
  }
  if (lang === "en") noHan();
}

setWeek("winter");
const selectedPlot = chart(trade);
group(selectedPlot, "voluntary_dual").events.click();
assert.equal(state.arm, "voluntary_dual");
assert.equal(get("#ctrl-arm").value, "voluntary_dual");
setArm(arm);
assert.equal(group(chart(trade), arm).attrs["aria-pressed"], "true");
let prevented = false;
group(chart(trade), "direct_2h_sync").events.keydown({key: " ", preventDefault: () => { prevented = true; }});
assert.ok(prevented);
assert.equal(get("#ctrl-arm").value, "direct_2h_sync");

kpi(arm).pv_50.delta_E_reg_mwh = -175;
click("tradeoff-metric-tabs", "pv", "mode");
let svg = chart(trade);
assert.deepEqual(ticks(svg, "right").map((n) => n.textContent), ["-300", "-150", ...expected.pv]);
assert.deepEqual(ticks(svg, "left").map((n) => n.textContent), expected.percent);
assert.deepEqual(ticks(svg, "left").map((n) => n.attrs.y), ticks(svg, "right").slice(2).map((n) => n.attrs.y));
const zero = 26 + 224 * 4 / 6;
close(+bar(group(svg, arm), "dE").attrs.y, zero);
close(+bar(group(svg, arm), "dE").attrs.height, 224 * 175 / 900);
assert.match(tips(trade, group(svg, arm)), /-175 MWh/);

kpi(arm).comfort.all[cold] = null;
kpi("voluntary_dual").comfort.all[cold] = 0.00123;
click("tradeoff-metric-tabs", "social", "mode");
svg = chart(trade);
assert.equal(bar(group(svg, arm), "comf"), undefined);
assert.match(tips(trade, group(svg, arm)), /Cold exposure.*<strong>—<\/strong>/);
assert.match(tips(trade, group(svg, "voluntary_dual")), /0\.00123 K·h\/dw·d/);
assert.ok(svg.children.some((n) => n.className === "bar-value" && n.textContent === "<0.01"));
assert.match(fs.readFileSync(path.join(path.dirname(process.argv[1]), "styles.css"), "utf8"), /\.bar-value\s*\{[^}]*pointer-events: none/);
""")


def test_thermal_annual_equity_and_inspector_legend_parity(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
renderActiveLayer();
languages[1].events.click();
clickTab("method-thermal");
for (const [id, types] of [
  ["geak", Array(4).fill("bar")], ["tau", ["bar", "bar"]], ["wcc", ["line", "line", "line"]],
]) legendMatches(get(`#method-${id}-legend`), chart(`method-${id}-chart`), types);
assert.ok(chart("method-histogram").children.some((n) => n.attrs["data-axis"] === "left" && n.textContent === "Buildings"));
assert.ok(chart("method-wcc-chart").children.some((n) => n.attrs["stroke-dasharray"] === "5 4" && n.attrs["stroke-width"] === "1.7"));
assert.match(hover("method-wcc-chart"), /Weather compensation/);
clickTab("method-nonhvac");
clickTab("method-dr");
const byHousing = state.core.method_reference.survey_stats.by_housing;
byHousing.MFH.hems_consent.dryer = 0;
click("method-wet-tabs", "MFH");
for (const [id, n] of [["method-survey-thermal", 2], ["method-survey-wet", 4]]) {
  const box = get("#" + id);
  legendMatches(box.children[1], chart(id), Array(n).fill("bar"));
  assert.ok(chart(id).children.some((mark) => mark.attrs["data-axis"] === "left" && mark.textContent === "Share of respondents (%)"));
}
assert.ok(marks(chart("method-survey-wet"), "rect").some((n) => n.attrs.height === "0"));

clickTab("temporal");
const annual = "chart-annual-monthly";
let svg = chart(annual);
let legend = get("#" + annual).children.find((n) => n.className === "legend-row");
legendMatches(legend, svg, ["bar", "bar", "bar", "line"]);
assert.equal(marks(svg, "polyline")[0].attrs["stroke-width"], "2.6");
click("annual-mode-tabs", "thermal", "mode");
svg = chart(annual);
legend = get("#" + annual).children.find((n) => n.className === "legend-row");
legendMatches(legend, svg, ["bar", "bar", "bar"]);
assert.equal(legend.children.filter((n) => n.children[1].textContent.endsWith(" (Left axis)")).length, 2);
assert.ok(legend.children[2].children[1].textContent.endsWith(" (Right axis)"));
assert.deepEqual(svg.children.filter((n) => n.attrs["data-axis"]).map((n) => n.textContent),
  ["Delivered heat (GWhₜₕ)", "HP heating electricity (GWhₑ)"]);
const firstMonth = state.core.annual_baseline.monthly["1"];
const [dh, other, hp] = marks(svg, "rect").filter((n) => n.attrs["data-series"]);
const max = (side) => +svg.children.filter((n) => n.attrs["data-tick"] === side).at(-1).textContent;
close(+dh.attrs.height + +other.attrs.height, (firstMonth.dh_mwh_th + firstMonth.other_mwh_th) / 1000 * 244 / max("left"));
close(+dh.attrs.height, firstMonth.dh_mwh_th / 1000 * 244 / max("left"));
close(+other.attrs.y + +other.attrs.height, +dh.attrs.y);
close(+hp.attrs.height, firstMonth.hp_heating_mwh_e / 1000 * 244 / max("right"));
close(+hp.attrs.y + +hp.attrs.height, +dh.attrs.y + +dh.attrs.height);
assert.ok(+hp.attrs.x > +dh.attrs.x + +dh.attrs.width);

get("#ctrl-ts-channel").events.change({target: {value: "total_pv"}});
legendMatches(get("#weekly-ts-legend"), chart("chart-weekly-ts"), ["line", "line", "area", "window", "window"]);
const equity = get("#chart-equity-bars");
const missing = state.core.equity[0];
missing.weeks.winter.voluntary_dual.cold_K_h_per_dw_day = null;
for (const arm of ["voluntary_dual", "direct_5h"]) {
  get("#ctrl-arm").events.change({target: {value: arm}});
  svg = chart("chart-equity-bars");
  legendMatches(equity.children[1], svg, ["bar", "bar"]);
  assert.ok(svg.children.some((n) => n.attrs["data-axis"] === "left" && n.textContent === "K·h/dw·d"));
  const group = svg.children.find((n) => n.tag === "g" && n.children.filter((p) => p.attrs["data-series"]).length === 1);
  assert.ok(group);
  group.events.focus();
  assert.match(equity.querySelector(".chart-tooltip").innerHTML, /Voluntary DR.*<strong>—<\/strong>/);
}
clickTab("validation");
noHan();

const record = state.core.inspector_index.find(({heatingSystem}) => heatingSystem === "HeatPump") ?? state.core.inspector_index[0];
const inspector = JSON.parse(fs.readFileSync(path.join(output, "data", "inspectors", record.egid + ".json"), "utf8"));
state.inspDay = "0";
inspector.weeks.winter.arms[state.arm].blinds_on[3] = 1;
renderInspectorDetail(inspector);
const temp = chart("chart-insp-temp");
legendMatches(get("#insp-temp-legend"), temp, ["line", "line", "line", "window", "window", "window"]);
assert.deepEqual(marks(temp, "path").map((n) => n.attrs["stroke-dasharray"]), [undefined, "4 3", "5 4"]);
const electric = get("#insp-electric-legend");
legendMatches(electric, chart("chart-insp-electric"), [...Array(electric.children.length - 1).fill("line"), "area"]);
noHan();
""")


def test_packaged_comparison_matches_both_source_bundles(built_dashboard):
    study_dir = dash.REPO_ROOT / dash.DEFAULT_INPUT.parent
    core = json.loads((built_dashboard / "data/core.json").read_text())
    compare = core["overview_compare"]
    second = json.loads((built_dashboard / compare["scenario2_url"]).read_text())
    primary_source = json.loads((study_dir / "dashboard_data.json").read_text())
    second_source = json.loads((study_dir / "scenario_2pct_wfh/dashboard_data.json").read_text())
    fields = ("meta", "annual_baseline", "weeks", "sensitivities", "equity",
              "location_equity", "spatial_grids", "buildings_table")
    assert set(second) == {*fields, "inspector_index"}
    for dashboard, source in ((core, primary_source), (second, second_source)):
        for key in set(fields) - {"weeks"}:
            assert dashboard[key] == source[key]
        assert set(dashboard["weeks"]) == set(source["weeks"])
        for season, original in source["weeks"].items():
            denominator = 250.0 * sum(original["arms"]["baseline"]["timeseries_15min"]["wet_mw"][:672])
            assert dashboard["weeks"][season] == {**original, "baseline_wet_kwh_week": denominator}
    assert compare["scenario2_url"] == "data/scenario_2pct_wfh.json"
    assert compare["scenario2_inspectors_dir"] == "data/inspectors_2pct_wfh"
    assert compare["meta"] == second["meta"]
    assert compare["annual_baseline"] == {key: second["annual_baseline"][key] for key in ("monthly", "total")}
    assert compare["location_equity"] == second["location_equity"]
    for data in (core, second):
        assert {(row["location_tier"], row["class"]) for row in data["location_equity"]} == {
            (tier, kind) for tier in ("Urban", "Intermediate", "Rural") for kind in ("SFH", "MFH")
        }
        assert sum(row["n_sampled_buildings"] for row in data["location_equity"]) == data["meta"]["sample_buildings"]
    assert core["meta"]["sample_buildings"] == 480  # Frozen Scenario A / S1.
    assert second["meta"]["sample_buildings"] == 540
    assert core["meta"]["provenance"]["weather_label"].startswith("TMYx")
    assert "GWL2.5" in second["meta"]["provenance"]["weather_label"]
    assert second["meta"]["provenance"]["sampling_design"] == {"coupled_existing": 370, "new_build_stratified": 170}
    assert (core["meta"]["population_buildings"], second["meta"]["population_buildings"]) == (32145, 40704)
    assert (core["meta"]["population_dwellings"], second["meta"]["population_dwellings"]) == (151291, 195462)
    assert second["meta"]["target_cluster0_share"] == 0.65

    baseline = core["baseline_2024"]
    assert baseline["year"] == 2024
    assert list(baseline["monthly"]) == list(map(str, range(1, 13)))
    report = json.loads((study_dir / "validation_report.json").read_text())
    checks = {row["check"]: row["metrics"] for row in report["checks"]}
    closure = checks[1]["closure"]
    for historical, raw in [
        (baseline["annual"], closure["annual_MWh"]),
        *((baseline["monthly"][month], raw) for month, raw in closure["monthly_MWh"].items()),
    ]:
        assert historical["non_hvac_mwh_e"] == raw["private"]
        assert historical["hp_heating_mwh_e"] == raw["hp"]
        assert historical["resistance_heating_mwh_e"] == raw["resistance"]
        assert historical["electric_heating_mwh_e"] == pytest.approx(raw["hp"] + raw["resistance"])
        assert historical["hp_cooling_mwh_e"] == raw["cool"]
        assert historical["total_electric_mwh_e"] == pytest.approx(
            raw["private"] + raw["hp"] + raw["resistance"] + raw["cool"]
        )
        assert historical["dh_mwh_th"] == raw["DistrictHeating"]
        assert historical["other_mwh_th"] == pytest.approx(sum(raw[fuel] for fuel in ("Gas", "Oil", "Wood")))
        assert historical["pv_generation_mwh"] == raw["pv"]
        assert historical["pv_self_consumed_mwh"] == raw["self_consumed"]
    hindcast = checks[7]["hindcast"]
    assert baseline["annual"]["pv_generation_mwh"] / 1000 == pytest.approx(hindcast["generation_GWh_e"])
    assert baseline["annual"]["pv_private_self_consumption"] * 100 == pytest.approx(hindcast["self_consumption_pct"])

    grids = ("grid_x", "grid_y", "lat", "lon", "n_buildings", "winter_peak_shed_kw", "summer_peak_shed_kw",
             "wet_shifted_kwh_week", "winter_cold_staggered_kh_per_dw", "summer_overheat_28_staggered_kh_per_dw",
             "pv_50_annual_mwh")
    assert compare["spatial_grids"] == [{key: row[key] for key in grids} for row in second["spatial_grids"]]
    diurnal_fields = {
        "wet_mw", "hp_elec_mw", "cool_elec_mw", "pv_50_mw",
        "mean_t_air_hp", "mean_t_air_dh", "mean_t_air_other", "t_out_C",
    }
    assert set(compare["weeks"]) == {"winter", "spring", "summer"}
    for season, week in compare["weeks"].items():
        original = second["weeks"][season]
        assert set(week) == {"dr_potential", "baseline_wet_kwh_week", "arms"}
        assert week["baseline_wet_kwh_week"] == original["baseline_wet_kwh_week"]
        assert week["dr_potential"] == original["dr_potential"]
        assert set(week["arms"]) == set(ARMS)
        for arm, compact in week["arms"].items():
            full = original["arms"][arm]
            assert compact["kpis"] == full["kpis"]
            if arm not in {"baseline", "direct_2h_staggered"}:
                assert set(compact) == {"kpis"}
                continue
            assert set(compact) == {"kpis", "diurnal_96"}
            assert set(compact["diurnal_96"]) == diurnal_fields
            for field, diurnal in compact["diurnal_96"].items():
                assert len(diurnal) == STEPS_DAY
                series = full["timeseries_15min"][field]
                assert diurnal == pytest.approx([sum(series[i::96]) / 7 for i in range(96)])

    for dashboard, source, directory in [
        (core, primary_source, "data/inspectors"),
        (second, second_source, compare["scenario2_inspectors_dir"]),
    ]:
        roster = {**source["inspector_buildings"], **source["inspector_buildings_supplemental"]}
        assert {row["egid"] for row in dashboard["inspector_index"]} == set(roster)
        folder = built_dashboard / directory
        assert {file.stem for file in folder.glob("*.json")} == set(roster)
        for egid, original in roster.items():
            record = json.loads((folder / f"{egid}.json").read_text())
            assert record["egid"] == egid
            assert record["weeks"] == original["weeks"]


def test_two_scenario_overview_renders_synchronized_sections_in_both_languages(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
const svgs = (id) => descendants(get("#" + id)).filter((n) => n.tag === "svg");
const ticks = (svg, side) => marks(svg, "text").filter((mark) => mark.attrs["data-tick"] === side).map((mark) => mark.textContent);
const group = (svg, index) => svg.children.find((n) => +n.attrs["data-category"] === index);
const mapped = (id, attr) => descendants(get("#" + id)).filter((n) => n.attrs[attr] !== undefined);
const pair = (id) => {
  const charts = svgs(id);
  assert.equal(charts.length, 2, id);
  for (const side of ["left", "right"]) assert.deepEqual(ticks(charts[0], side), ticks(charts[1], side), id);
  return charts;
};
const scenarios = [state.core, state.core.overview_compare];
const arms = ["baseline", "voluntary_dual", "direct_2h_staggered"];
const number = (value, digits) => value.toLocaleString("en-US", {minimumFractionDigits: digits, maximumFractionDigits: digits});
const mapMetrics = ["winter_peak_shed_kw", "summer_peak_shed_kw", "wet_shifted_kwh_week",
  "winter_cold_staggered_kh_per_dw", "summer_overheat_28_staggered_kh_per_dw", "pv_50_annual_mwh"];
renderActiveLayer();
assert.equal(state.layer, "overview");
assert.deepEqual(requests, []);
for (const lang of ["zh", "en"]) {
  if (lang === "en") languages[1].events.click();
  const en = lang === "en";
  const [a, b] = get("#comparison-banner").children.map((n) => n.innerHTML);
  assert.match(a, /32,145.*151,291.*47.0%/s);
  assert.match(b, /40,704.*195,462.*76.9%.*65.0%/s);
  assert.match(a, en ? /Scenario A · 1% Low Growth \(Routine Occupancy\)/ : /情景 A · 1% 低增长（常规作息）/);
  assert.match(a, en ? /M1\+M2\+M3 adoption · TMYx weather · Sample n = 480/ : /技术扩散 M1\+M2\+M3 · TMYx 天气 · 样本 n = 480/);
  assert.match(b, en ? /Scenario B · 2% High Growth \(Expanded WFH · CH2025 GWL 2.5\)/ : /情景 B · 2% 高增长（扩大 WFH · CH2025 GWL 2.5）/);
  assert.match(b, en ? /CH2025 GWL 2.5 \(Pully\) · Coupled sample n = 540 \(370 existing \+ 170 new\)/
    : /CH2025 GWL 2.5（Pully） · 耦合样本 n = 540（370 既有 \+ 170 新建）/);
  const annual = get("#comparison-annual").innerHTML;
  assert.doesNotMatch(a + annual, /1% Baseline|Baseline Occupancy/i);
  assert.match(annual, /286.5.*365.2.*436.8/s);
  assert.match(annual, en ? /Electrified heating \(HP\).*<small>HP 32.8 \+ resistance 42.6<\/small>/s
    : /电气化供暖（热泵）.*<small>热泵 32.8 \+ 直热电暖 42.6<\/small>/s);
  assert.match(annual, en ? /2024 Baseline.*2050 · 1% Low Growth.*2050 · 2% WFH · GWL2.5.*Scenario B vs. A/s
    : /2024 基准.*2050 · 1% 低增长.*2050 · 2% WFH · GWL2.5.*情景 B 对比 情景 A/s);
  assert.match(annual, /— \/ 25.0%.*35.6% \/ 17.0%.*38.1% \/ 16.2%/s);
  click("comparison-energy-tabs", "electric");
  for (const svg of pair("comparison-monthly")) {
    const jan = group(svg, 0);
    assert.equal(marks(jan, "rect").filter((mark) => mark.attrs["data-year"] === "2024").length, 3);
    assert.equal(marks(jan, "rect").filter((mark) => mark.attrs["data-year"] === "2050").length, 3);
    const bars = marks(jan, "rect").filter((mark) => mark.attrs["data-year"]);
    assert.ok(+bars[0].attrs.width < +bars.at(-1).attrs.width);
    assert.ok(+bars[0].attrs.x < +bars.at(-1).attrs.x);
    const [historical, scenario] = marks(svg, "polyline");
    assert.equal(historical.attrs.stroke, "#8d6e3f");
    assert.equal(historical.attrs["stroke-dasharray"], "5 4");
    assert.equal(scenario.attrs.stroke, "#b87a1c");
  }
  legendMatches(get("#comparison-energy-legend"), chart("comparison-monthly"), [...Array(6).fill("bar"), "line", "line"]);
  click("comparison-energy-tabs", "heating");
  const heatingLegend = legendText(get("#comparison-energy-legend"));
  assert.ok(heatingLegend.includes(en ? "2050 · Electrified heating (HP)" : "2050 · 电气化供暖（热泵）"));
  assert.ok(heatingLegend.includes(en ? "2024 · Electric heating (HP + resistance)" : "2024 · 电供暖（热泵 + 直热）"));
  for (const svg of pair("comparison-monthly")) {
    const jan = group(svg, 0);
    assert.equal(marks(jan, "rect").filter((mark) => mark.attrs["data-axis"] === "right").length, 2);
    assert.equal(marks(svg, "polyline").length, 0);
    assert.ok(marks(svg, "text").some((mark) => mark.textContent === (en ? "Electrified heating (GWhₑ)" : "电气化供暖 (GWhₑ)")));
  }
  for (const week of ["winter", "spring", "summer"]) {
    click("comparison-season-tabs", week);
    pressed("comparison-season-tabs", week);
    assert.equal(state.comparison.week, week);
    for (const [i, svg] of pair("comparison-comfort").entries()) {
      const data = scenarios[i];
      const entry = data.weeks[week];
      const groups = marks(svg, "g");
      assert.equal(groups.length, 3);
      assert.deepEqual(ticks(svg, "left"), ["0", "25", "50", "75", "100"]);
      assert.ok(marks(svg, "text").some((mark) => mark.textContent === (
        en ? "Conflicts & wet load shifted (%)" : "违背率与湿家电移峰 (%)")));
      const axis = marks(svg, "line").filter((mark) => mark.attrs.x1 === "66");
      const plotHeight = +axis[0].attrs.y1 - +axis.at(-1).attrs.y1;
      groups.forEach((g, arm) => {
        const bars = marks(g, "rect").filter((mark) => mark.attrs["data-series"]);
        assert.deepEqual(bars.map((bar) => bar.attrs["data-series"]), ["conflict", "wet-shift", "exposure"]);
        const appliance = entry.arms[arms[arm]].kpis.appliances;
        const wetPct = 100 * appliance.wet_kwh_shifted / entry.baseline_wet_kwh_week;
        close(+bars[1].attrs.height / plotHeight * 100, wetPct);
        g.events.focus();
        const tip = descendants(get("#comparison-comfort")).find((n) => n.className === "chart-tooltip" && !n.hidden);
        assert.match(tip.innerHTML, en ? /Wet-appliance load shifted \(%\)/ : /湿家电移峰占比 \(%\)/);
        assert.match(tip.innerHTML, en ? /Cumulative task delay/ : /累计任务延迟/);
        assert.ok(tip.innerHTML.includes(number(appliance.chore_delay_total_task_h / data.meta.weighted_dwellings, 2)
          + (en ? " h/dw·wk" : " h/户·周")));
        assert.match(tip.innerHTML, en ? /Median delay per shifted task/ : /每项移峰任务延迟中位数/);
        assert.ok(tip.innerHTML.includes(number(appliance.chore_delay_median_h, 1) + " h"));
        assert.doesNotMatch(tip.innerHTML, /undefined|NaN/);
        g.events.blur();
      });
    }
    const comfortLegend = get("#comparison-comfort-legend");
    legendMatches(comfortLegend, chart("comparison-comfort"), Array(3).fill("bar"));
    assert.deepEqual(comfortLegend.children.map((entry) => entry.children[0].children[0].attrs.fill),
      ["#864a3d", "#1b8a5a", "#b54826"]);
    assert.deepEqual(comfortLegend.children.map((entry) => entry.children[1].textContent.match(/\((Left axis|Right axis|左轴|右轴)\)$/)[1]),
      en ? ["Left axis", "Left axis", "Right axis"] : ["左轴", "左轴", "右轴"]);
    if (week === "winter") {
      const entries = scenarios.map(({ weeks }) => weeks[week]);
      const denominators = entries.map((entry) => entry.baseline_wet_kwh_week);
      const wetBarHeight = (svg) => +marks(marks(svg, "g")[2], "rect")
        .find((bar) => bar.attrs["data-series"] === "wet-shift").attrs.height;
      const heights = pair("comparison-comfort").map(wetBarHeight);
      entries.forEach((entry) => { delete entry.baseline_wet_kwh_week; });
      click("comparison-season-tabs", week);
      pair("comparison-comfort").map(wetBarHeight).forEach((height, i) => close(height, heights[i]));
      entries.forEach((entry, i) => { entry.baseline_wet_kwh_week = denominators[i]; });
    }
    const conflictSeason = en ? {winter: "Winter", spring: "Spring", summer: "Summer"}[week]
      : {winter: "冬季", spring: "春季", summer: "夏季"}[week];
    assert.ok(legendText(get("#comparison-equity-legend")).includes(en
      ? "Willingness conflicts (" + conflictSeason + ", %)" : "意愿违背率（" + conflictSeason + "，%）"));
    for (const [i, svg] of pair("comparison-pv").entries()) {
      const expected = scenarios[i].weeks[week].dr_potential;
      assert.equal(marks(svg, "g").length, 4);
      assert.equal(svg.children.find((mark) => mark.attrs["data-dr-divider"]).attrs["data-dr-divider"], "3");
      const dr = group(svg, 3);
      const [hp, wet, preheat, midday] = marks(dr, "rect").filter((mark) => mark.attrs["data-series"]);
      assert.deepEqual([hp, wet, preheat, midday].map((mark) => mark.attrs.fill),
        ["#40648c", "#1b8a5a", "#c26d2c", "#5996bc"]);
      assert.ok([hp, wet, preheat, midday].every((mark) => mark.attrs["data-axis"] === "right"));
      const zero = +svg.children.find((mark) => mark.attrs["data-shared-zero"]).attrs.y1;
      close(+hp.attrs.y + +hp.attrs.height, zero);
      close(+wet.attrs.y + +wet.attrs.height, +hp.attrs.y);
      close(+preheat.attrs.y, zero);
      close(+midday.attrs.y, +preheat.attrs.y + +preheat.attrs.height);
      close(+hp.attrs["data-value"], expected.hp_evening_shed_mwh);
      close(+wet.attrs["data-value"], expected.wet_evening_shed_mwh);
      close(+preheat.attrs["data-value"], -expected.hp_daytime_add_mwh);
      close(+midday.attrs["data-value"], -expected.wet_daytime_add_mwh);
      const net = marks(dr, "text").filter((mark) => mark.attrs["data-dr-total"]);
      assert.match(net[0].textContent, /^\+\d/);
      assert.match(net[1].textContent, /^−\d/);
      assert.ok(+net[0].attrs.y < zero && +net[1].attrs.y > zero);
      assert.deepEqual(ticks(svg, "left"), ["0", "25", "50", "75", "100"]);
      assert.ok(ticks(svg, "right").some((v) => v.startsWith("-")));
      for (let arm = 0; arm < arms.length; arm++) {
        const g = group(svg, arm);
        const bars = marks(g, "rect").filter((mark) => mark.attrs["data-series"]);
        const labels = marks(g, "text").filter((mark) => mark.attrs["data-bar-label"]);
        assert.deepEqual(labels.map((mark) => mark.attrs["data-bar-label"]), ["building-pv", "regional-pv", "added-regional-pv"]);
        assert.ok(bars.slice(0, 2).every((bar) => +bar.attrs.y <= zero));
        labels.forEach((label, j) => {
          const bar = bars[j];
          close(+label.attrs.x, +bar.attrs.x + +bar.attrs.width / 2);
          assert.ok(+label.attrs.y < +bar.attrs.y);
          assert.match(label.textContent, j < 2 ? /^\d+%$/ : arm === 0 ? /^0$/ : /^[+−]\d/);
        });
      }
      dr.events.focus();
      const tip = descendants(get("#comparison-pv")).find((n) => n.className === "chart-tooltip" && !n.hidden);
      assert.match(tip.innerHTML, lang === "en" ? /HP evening shed/ : /热泵晚峰削减/);
      dr.events.blur();
    }
    legendMatches(get("#comparison-pv-legend"), chart("comparison-pv"), Array(7).fill("bar"));
    const diurnal = mapped("comparison-diurnal-rows", "data-diurnal");
    assert.deepEqual(diurnal.map((svg) => svg.attrs["data-diurnal"]), ["wet", "wet", "hp", "hp", "temp", "temp"]);
    for (let i = 0; i < diurnal.length; i += 2) {
      assert.deepEqual(ticks(diurnal[i], "left"), ticks(diurnal[i + 1], "left"));
      for (const svg of diurnal.slice(i, i + 2)) {
        assert.equal(marks(svg, "rect").filter((mark) => mark.attrs["data-window"]).length, 2);
        const lines = marks(svg, "polyline");
        assert.equal(lines.length, i === 4 ? 3 : 2);
        assert.ok(lines.every((line) => line.attrs.points.split(" ").length === 96));
        assert.equal(lines[0].attrs["stroke-dasharray"], "5 4");
        assert.equal(lines[1].attrs.stroke, ["#1b8a5a", "#0b6e72", "#0b6e72"][i / 2]);
      }
    }
    const first = diurnal[0];
    const hit = marks(first, "rect").find((mark) => mark.events.pointermove);
    hit.events.pointermove({clientX: first.clientWidth * (+hit.attrs.x + +hit.attrs.width * 41 / 96) / 560, clientY: 70});
    const tip = descendants(get("#comparison-diurnal-rows")).find((n) => n.className === "chart-tooltip" && !n.hidden);
    assert.match(tip.innerHTML, /10:15.*MWₑ/);
    hit.events.pointerleave();
    const hpLegend = get("#comparison-diurnal-rows").children[1].children.at(-1);
    assert.equal(hpLegend.children[1].children[1].textContent, en ? "Staggered 2h HP" : "2h 错峰热泵");
  }
  assert.deepEqual(buttons("comparison-map-tabs").map((btn) => btn.dataset.value), mapMetrics);
  for (const metric of mapMetrics) {
    click("comparison-map-tabs", metric);
    const maps = mapped("comparison-maps", "data-map-metric");
    assert.equal(maps.length, 2);
    assert.ok(maps.every((map) => map.tag === "canvas" && map.attrs["data-map-metric"] === metric));
    assert.equal(maps[0].attrs["data-domain"], maps[1].attrs["data-domain"]);
    const values = scenarios.flatMap((s) => s.spatial_grids.map((g) => g[metric])).filter(Number.isFinite).sort((a, b) => a - b);
    assert.deepEqual(maps[0].attrs["data-domain"].split(",").map(Number),
      [Math.min(0, values[0]), Math.max(0.01, values[Math.floor(values.length * 0.96)])]);
  }
  const strips = mapped("comparison-location", "data-location-strip");
  assert.equal(strips.length, 2);
  assert.deepEqual(ticks(strips[0], "location"), ticks(strips[1], "location"));
  for (const svg of strips) {
    const tracks = marks(svg, "text").filter((mark) => "data-track" in mark.attrs);
    assert.deepEqual(tracks.map((track) => +track.attrs.x), [98, 214, 330, 446]);
    assert.deepEqual(tracks.map((track) => track.textContent),
      en ? ["Mix", "Winter <19°C", "Summer >28°C", "Conflicts"] : ["建筑构成", "冬 <19°C", "夏 >28°C", "违背率"]);
    const bars = marks(svg, "rect").filter((mark) => mark.attrs["data-series"]);
    assert.equal(bars.length, 15);
    assert.ok(bars.every((bar) => bar.children.some((title) => title.tag === "title" && title.textContent)));
  }
  const tables = descendants(get("#comparison-location")).filter((n) => n.className?.includes("comparison-location-table"));
  assert.equal(tables.length, 2);
  assert.match(tables[0].innerHTML, lang === "en" ? /n=6 thin/ : /n=6 样本较少/);
  for (const [i, table] of tables.entries()) {
    assert.match(table.innerHTML, en ? /Willingness conflicts \(Summer, %\)/ : /意愿违背率（夏季，%）/);
    assert.match(table.innerHTML, en ? /Winter &lt;19°C.*Summer &gt;28°C/s : /冬 &lt;19°C.*夏 &gt;28°C/s);
    assert.ok(table.innerHTML.includes("n = " + scenarios[i].meta.sample_buildings));
    assert.deepEqual([...table.innerHTML.matchAll(/<col style="width: ([\d.]+)%">/g)]
      .map(([, percent]) => Math.round(+percent * 6.2)), [94, 120, 58, 98, 84, 88, 78]);
    assert.equal([...table.innerHTML.matchAll(/<th scope="col">/g)].length, 7);
    assert.equal([...table.innerHTML.matchAll(/class="location-subrow"/g)].length, 6);
    const data = scenarios[i].location_equity;
    const outcomes = ["Urban", "Intermediate", "Rural"].flatMap((tier) =>
      [null, "SFH", "MFH"].map((kind) => {
        const members = data.filter((row) => row.location_tier === tier && (!kind || row.class === kind));
        const dw = members.reduce((sum, row) => sum + row.weighted_dwellings, 0);
        const total = (season, field) => members.reduce((sum, row) => sum + row.weeks[season].direct_2h_staggered[field], 0);
        return [
          number(total("winter", "occupied_cold_dwelling_K_h") / (7 * dw), 2),
          number(total("summer", "occupied_hot_28_dwelling_K_h") / (7 * dw), 2),
          (100 * total("summer", "willingness_violation_dwellings") / dw).toFixed(1) + "%",
        ];
      }));
    const rows = [...table.innerHTML.matchAll(/<tr class="location-(?:total|subrow)">([\s\S]+?)<\/tr>/g)];
    assert.deepEqual(rows.map(([, row]) => [...row.matchAll(/<td>(.*?)<\/td>/g)].slice(-3).map(([, value]) => value)), outcomes);
  }
  if (lang === "en") noHan();
}
assert.deepEqual(requests, []);
""")


def test_summary_switches_scenario_and_location_equity_rolls_up_exactly(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
(async () => {
  renderActiveLayer();
  languages[1].events.click();
  clickTab("summary");
  assert.equal(get("#global-controls").hidden, false);
  const kpis = get("#overview-kpis").innerHTML;
  assert.match(get("#summary-scorecard-stock").textContent, /32,145.*Sample n = 480/);
  const change = (value) => get("#ctrl-scenario").events.change({target: {value}});
  const loading = change("2pct_wfh");
  assert.equal(state.scenario2, null);
  assert.equal(get("#layer-summary").hidden, true);
  assert.match(get("#scenario-status").textContent, /Loading Scenario B · 2% High Growth/);
  await loading;
  assert.equal(get("#layer-summary").hidden, false);
  assert.equal(get("#scenario-status").hidden, true);
  assert.match(get("#summary-scorecard-stock").textContent, /40,704.*Sample n = 540/);
  assert.notEqual(get("#overview-kpis").innerHTML, kpis);
  assert.ok(chart("chart-overview-tradeoff"));
  assert.ok(chart("chart-overview-sensitivity"));
  assert.match(get("#table-overview-scorecard").innerHTML, /MWh/);
  assert.equal([...get("#table-overview-scorecard").innerHTML.matchAll(/<tr class="clickable[^"]*" data-arm=/g)].length, 5);
  click("sens-tabs", "weekend", "sens");
  assert.ok(chart("chart-overview-sensitivity"));
  click("sens-tabs", "alpha", "sens");
  await change("1pct_base");
  assert.equal(get("#overview-kpis").innerHTML, kpis);
  await change("2pct_wfh");
  assert.deepEqual(requests, ["data/scenario_2pct_wfh.json"]);

  clickTab("temporal");
  click("equity-dim-tabs", "location_tier", "dim");
  assert.equal(get("#equity-location-tabs").hidden, false);
  const table = get("#table-equity");
  const assertGroups = (tiers) => {
    const svg = chart("chart-equity-bars");
    assert.equal(marks(svg, "g").length, tiers.length);
    assert.ok(marks(svg, "g").every((group) => marks(group, "rect").filter((bar) => bar.attrs["data-series"]).length === 5));
    assert.deepEqual([...table.innerHTML.matchAll(/data-location-tier="([^"]+)"/g)].map((match) => match[1]), tiers);
    for (const tier of tiers) assert.equal([...table.innerHTML.matchAll(new RegExp(`data-location-parent="${tier}" hidden`, "g"))].length, 2);
  };
  assertGroups(["Urban", "Intermediate", "Rural"]);
  assert.match(table.innerHTML, /Sample n/);
  click("equity-location-tabs", "two");
  assertGroups(["Urban", "Non-urban"]);
  const nonUrban = state.scenario2.location_equity.filter((row) => row.location_tier !== "Urban");
  const compare = (members, result) => {
    const sum = (field) => members.reduce((total, row) => total + row[field], 0);
    const dw = sum("weighted_dwellings");
    for (const field of ["pop_buildings", "pop_dwellings", "n_sampled_buildings", "weighted_dwellings"]) {
      close(result[field], sum(field));
    }
    for (const arm of Object.keys(result.arms)) {
      const totals = (field) => members.reduce((n, row) => n + row.weeks.winter[arm][field], 0);
      const outcome = result.arms[arm];
      close(outcome.exposure, totals("occupied_cold_dwelling_K_h") / (7 * dw), 1e-12);
      close(outcome.conflicts, totals("willingness_violation_dwellings") / dw, 1e-12);
      close(outcome.wetMwh, totals("wet_kwh_shifted") / 1000, 1e-12);
      close(outcome.delay, totals("chore_delay_total_task_h") / dw, 1e-12);
    }
  };
  const grouped = locationGroups(state.scenario2.location_equity, "winter", true)[1];
  compare(nonUrban, grouped);
  for (const result of grouped.classes) compare(nonUrban.filter((row) => row.class === result.kind), result);
  const toggle = document.querySelectorAll("#table-equity [data-location-toggle]").find((btn) => btn.dataset.locationToggle === "Non-urban");
  const subrows = document.querySelectorAll('#table-equity [data-location-parent="Non-urban"]');
  toggle.events.click();
  assert.equal(toggle.attrs["aria-expanded"], "true");
  assert.ok(subrows.every((row) => !row.hidden));
  assert.ok(state.expandedLocationTiers.has("Non-urban"));
  toggle.events.click();
  assert.ok(subrows.every((row) => row.hidden));
  get("#ctrl-week").events.change({target: {value: "summer"}});
  assert.match(table.innerHTML, /&gt;28°C/);

  clickTab("spatial");
  const grid = state.pinnedGrid;
  const detail = get("#spatial-detail-body").innerHTML;
  assert.match(detail, /Summer staggered HP cooling shed · 17–20h mean/);
  assert.match(detail, /Summer staggered overheating &gt;28°C/);
  assert.ok(detail.includes((grid.summer_overheat_28_staggered_kh_per_dw / 7).toFixed(2) + " K·h/dw·d"));
  const selectSpatial = (value) => get("#ctrl-spatial-layer").events.change({target: {value}});
  const originalShed = grid.summer_peak_shed_kw;
  grid.summer_peak_shed_kw = -20;
  selectSpatial("summer_peak_shed_kw");
  assert.match(get("#spatial-legend").innerHTML, /-20.0 kWₑ\/grid/);
  grid.summer_peak_shed_kw = originalShed;
  selectSpatial("summer_overheat_28_staggered_kh_per_dw_day");
  assert.match(get("#spatial-legend").innerHTML, /K·h\/dw·d/);
  clickTab("inspector");
  await loadAndRenderInspector(state.inspEgid);

  for (const layer of ["overview", "method-thermal", "method-nonhvac", "method-dr", "validation"]) {
    clickTab(layer);
    assert.equal(get("#global-controls").hidden, true);
  }
  noHan();
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


def test_inspector_records_and_pending_requests_are_scoped_to_scenario(node, built_dashboard):
    run_study_harness(node, built_dashboard, r"""
(async () => {
  const detailUrl = "data/scenario_2pct_wfh.json";
  const loadFile = respond;
  const pending = new Map();
  const winterPicks = state.core.inspector_index.filter((row) => row.selection.includes("top_winter_cold"));
  const base = winterPicks.find((row) => row.heatingSystem === "HeatPump") || winterPicks[0];
  const scenario2 = await (await loadFile(detailUrl)).json();
  const second = scenario2.inspector_index[0];
  // Give both rosters one common EGID to verify cache isolation even when the IDs collide.
  scenario2.inspector_index = [{...second, egid: base.egid}];
  const baseUrl = `data/inspectors/${base.egid}.json`;
  const secondUrl = `data/inspectors_2pct_wfh/${base.egid}.json`;
  const secondFile = `data/inspectors_2pct_wfh/${second.egid}.json`;
  respond = (url) => {
    if (url === detailUrl) return Promise.resolve({ok: true, json: async () => scenario2});
    return new Promise((resolve) => pending.set(url, resolve));
  };
  clickTab("inspector");
  const first = loadAndRenderInspector(base.egid);
  assert.ok(state.inspRequests.has(`1pct_base:${base.egid}`));
  const initialPicker = get("#ctrl-insp-egid").innerHTML;
  const change = (value) => get("#ctrl-scenario").events.change({target: {value}});
  await change("2pct_wfh");
  const secondRequest = loadAndRenderInspector(base.egid);
  assert.notEqual(get("#ctrl-insp-egid").innerHTML, initialPicker);
  assert.ok(get("#inspector-quick-picks").innerHTML.includes(base.egid));
  assert.ok(state.inspRequests.has(`2pct_wfh:${base.egid}`));
  assert.ok(state.inspRequests.has(`1pct_base:${base.egid}`));
  const record2 = await (await loadFile(secondFile)).json();
  pending.get(secondUrl)({ok: true, json: async () => ({...record2, egid: base.egid})});
  await secondRequest;
  pending.get(baseUrl)(await loadFile(baseUrl));
  await first;
  assert.deepEqual(requests, [baseUrl, detailUrl, secondUrl]);
  assert.equal(state.inspectorRecord.meta.egid, second.egid);
  assert.equal(state.inspCache.get(`1pct_base:${base.egid}`).meta.egid, base.egid);
  assert.equal(state.inspCache.get(`2pct_wfh:${base.egid}`).meta.egid, second.egid);
  assert.equal(state.inspRequests.size, 0);
  await change("1pct_base");
  await loadAndRenderInspector(base.egid);
  assert.equal(state.inspectorRecord.meta.egid, base.egid);
  assert.equal(requests.length, 3);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.parametrize("package", ["built_dashboard", "built_portal", "built_public_portal"])
def test_dashboard_browser_layout_at_audited_widths(tmp_path, request, package):
    browser = next((binary for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell")
                    if (binary := shutil.which(name))), None)
    if not browser:
        pytest.skip("Chromium is required to measure browser SVG text and responsive layout")
    built_dashboard = request.getfixturevalue(package)
    # Exercise each real package at exact CSS widths, including both sides of the matrix breakpoint.
    (tmp_path / "data").symlink_to(built_dashboard / "data", target_is_directory=True)
    source = built_dashboard if package == "built_public_portal" else dash.ASSETS_DIR
    for filename in ("index.html", "app.js", "styles.css"):
        shutil.copy2(source / filename, tmp_path)
    runner = tmp_path / "layout.html"
    runner.write_text(r"""
<!DOCTYPE html>
<html lang="en"><meta charset="utf-8"><body>
<output id="result" data-status="pending"></output>
<script>
const checks = [];
const check = (pass, message) => { if (!pass) checks.push(message); };
const fits = (inner, outer) => inner.left >= outer.left - 1 && inner.right <= outer.right + 1
  && inner.top >= outer.top - 1 && inner.bottom <= outer.bottom + 1;
const intersect = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
const ready = (doc) => new Promise((resolve, reject) => {
  const timer = setInterval(() => {
    const banner = doc.querySelector("#loading-banner");
    if (banner?.classList.contains("loading-error")) {
      clearInterval(timer);
      reject(new Error(banner.textContent));
    } else if (doc.querySelector("#comparison-monthly .bar-group, #tech-maps canvas")) {
      clearInterval(timer);
      resolve();
    }
  }, 20);
});
async function exercise(frame, width) {
  const doc = frame.contentDocument;
  await ready(doc);
  await doc.fonts.ready;
  check(frame.contentWindow.innerWidth === width, `Unexpected viewport at ${width}px`);
  const click = (selector) => doc.querySelector(selector).click();
  const portal = doc.documentElement.classList.contains("portal");
  const waitForLayer = async (layer) => {
    click(`[data-layer="${layer}"]`);
    for (let i = 0; i < 150; i++) {
      const active = doc.querySelector(".layer.active");
      if (active?.id === "layer-" + layer && !active.hidden &&
          (layer !== "inspector" || active.querySelector("#chart-insp-temp svg") && active.querySelector("#inspector-status").hidden)) return;
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    throw Error("Loading failed for " + layer + " " + doc.querySelector("#scenario-status").textContent);
  };
  if (portal) check(doc.querySelector(".layer.active").id === "layer-project-overview", "Default tab");
  const external = doc.documentElement.classList.contains("public");
  for (const lang of external ? ["en"] : ["zh", "en"]) {
    if (!external) click(`#lang-switch [data-lang="${lang}"]`);
    const context = `${lang} ${width}px`;
    const swatches = () => {
      for (const el of doc.querySelectorAll(".layer.active .sw-svg")) {
        if (!el.getClientRects().length) continue;
        const {width, height} = el.getBoundingClientRect();
        check(width === 32 && height === 14, `Swatch size at ${context}: ${width}×${height}`);
        check(frame.contentWindow.getComputedStyle(el).flexShrink === "0", `Swatch flex at ${context}`);
      }
    };
    const axes = () => doc.querySelectorAll(".layer.active .axis-title").forEach((axis) => {
      if (axis.getClientRects().length) check(fits(axis.getBoundingClientRect(), axis.ownerSVGElement.getBoundingClientRect()),
        `Axis clips at ${context}: ${axis.textContent}`);
    });
    if (portal) {
      if (!external) await waitForLayer("project-overview");
      const quadrants = [...doc.querySelectorAll(".quadrant")];
      check(quadrants.length === 4 && doc.querySelectorAll(".matrix-chart svg").length === 24, "Matrix " + context);
      const sameRow = (a,b) => Math.abs(a.getBoundingClientRect().top - b.getBoundingClientRect().top) < 1;
      check(sameRow(quadrants[0], quadrants[1]) === (width >= 1280), "Quadrant layout " + context);
      const charts = quadrants[0].querySelectorAll(".matrix-chart");
      check(sameRow(charts[0], charts[1]) === (width >= (external ? 680 : 600)), "Chart layout " + context);
      const overview = doc.querySelector("#layer-project-overview");
      check(!/\bEV\b|电动汽车|kWh\/15 min|×10³ kW|m³\/event/.test(overview.textContent), "Obsolete copy " + context);
      const tree = overview.querySelector("#po-intro svg.scenario-tree");
      check(tree && fits(tree.getBoundingClientRect(), overview.querySelector("#po-intro").getBoundingClientRect()), "Tree " + context);
      const checkSvg = (svg, where) => {
        const box = svg.getBoundingClientRect();
        const divider = svg.querySelector(".matrix-divider")?.getBoundingClientRect();
        const labels = [...svg.querySelectorAll("text")].map((label) => ({
          text: label.textContent, rect: label.getBoundingClientRect(),
        }));
        labels.forEach(({text, rect}, i) => {
          check(rect.width > 0 && fits(rect, box), `Clipped ${text} at ${where}`);
          if (divider) check(!intersect(rect, divider), `Divider crosses ${text} at ${where}`);
          for (const other of labels.slice(0, i)) {
            check(!intersect(rect, other.rect), `Overlap ${text} and ${other.text} at ${where}`);
          }
        });
      };
      checkSvg(tree, context);
      if (external) {
        for (const drawer of doc.querySelectorAll(".setup-drawer, #po-intro details")) {
          const toggle = drawer.querySelector("summary");
          toggle.click();
          check(drawer.open && drawer.offsetHeight > toggle.offsetHeight, "Drawer failed to open " + context);
          toggle.click();
          check(!drawer.open, "Drawer failed to close " + context);
        }
        for (const label of tree.querySelectorAll(".tree-label")) {
          const box = label.closest("svg").querySelectorAll(".tree-node");
          check([...box].some(node => fits(label.getBoundingClientRect(), node.getBoundingClientRect())),
            `Tree box clips ${label.textContent} at ${context}`);
        }
        for (const svg of doc.querySelectorAll("#tech-bars .chart-plot-scroll > svg")) checkSvg(svg, context);
        check(doc.querySelector('#po-matrix-layout .active').dataset.value === "quad-2x3", "Public default");
        if (width === 1440) {
          const header = doc.querySelector(".topbar");
          const card = doc.querySelector("#po-matrix").closest("article");
          check(header.offsetHeight <= 70, "Tall public topbar " + header.offsetHeight);
          check(card.getBoundingClientRect().height <= 800, "Tall matrix card " + card.getBoundingClientRect().height);
          frame.contentWindow.scrollTo(0, card.getBoundingClientRect().top - header.offsetHeight - 1);
          const bounds = card.getBoundingClientRect();
          check(bounds.top >= header.getBoundingClientRect().bottom && bounds.bottom <= 900, "Matrix outside viewport");
          for (const node of card.querySelectorAll(".quadrant, .matrix-north, .matrix-south, .matrix-horizontal")) {
            check(node.offsetHeight > 0 && fits(node.getBoundingClientRect(), bounds), "Missing quadrant or axis");
          }
          frame.contentWindow.scrollTo(0, 0);
          for (const tab of doc.querySelectorAll("#po-comparison-energy-tabs button, #po-comparison-season-tabs button")) {
            tab.click();
            for (const svg of doc.querySelectorAll("#po-energy svg:not(.sw-svg)")) checkSvg(svg, context);
            for (const table of doc.querySelectorAll("#po-energy .table-wrap")) {
              check(table.scrollWidth <= table.clientWidth, "Table overflow " + context);
            }
          }
        }
      }
      const matrix = doc.querySelector("#po-matrix");
      const layouts = [...doc.querySelectorAll("#po-matrix-layout button")];
      check(layouts.length === 4, "Layout switch " + context);
      const rect = (el) => el.getBoundingClientRect();
      for (const button of layouts) {
        button.click();
        const mode = button.dataset.value, where = mode + " " + context;
        const quad = mode.startsWith("quad-");
        check(matrix.dataset.layout === mode && button.getAttribute("aria-pressed") === "true", where);
        check(doc.documentElement.scrollWidth === doc.documentElement.clientWidth &&
          matrix.scrollWidth === matrix.clientWidth, "Overflow " + where);
        check(matrix.querySelectorAll("svg").length === (quad ? 24 : 12), "Chart count " + where);
        const panels = [...matrix.querySelectorAll(quad ? ".quadrant" : ".matrix-panel")];
        check(panels.length === (quad ? 4 : 2), "Panel count " + where);
        check(sameRow(...panels) === (quad ? width >= 1280 : mode === "occ-lr" && width >= 1080), "Panel layout " + where);
        if (lang === "en") check(!/[\u4e00-\u9fff]/.test(matrix.closest("article").textContent), "Han text " + where);
        const swatches = [...doc.querySelectorAll("#po-matrix-key span")];
        check(swatches.length === (quad ? 3 : 5), "Legend count " + where);
        if (external) for (const node of doc.querySelectorAll(
          ".quadrant-heading, #po-matrix-key span, #tech-maps h3, #tech-bars h3, .comparison-banner, .scenario-caption")) {
          check(node.scrollWidth <= node.clientWidth + 1, "Clipped heading " + where + node.textContent);
        }
        for (const panel of panels) {
          const energy = [...panel.querySelectorAll('.matrix-chart[data-system="energy"]')];
          const water = [...panel.querySelectorAll('.matrix-chart[data-system="water"]')];
          if (mode !== "quad-3x2") {
            check(rect(energy[2]).bottom <= rect(water[0]).top, "Energy above Water " + where);
            check(sameRow(...energy) === (mode === "quad-2x3" ? width >= 680 : mode === "occ-tb" && width >= 1080),
              "Energy row " + where);
            check(sameRow(...water) === (width >= (mode === "occ-tb" ? 1080 : 680)), "Water row " + where);
            if (mode !== "occ-lr" && width >= 1080) energy.forEach((chart, i) => {
              check(Math.abs(rect(chart).left - rect(water[i]).left) < 1 &&
                Math.abs(rect(chart).width - rect(water[i]).width) < 1, "Dimension alignment " + where);
            });
          }
          for (const chart of [...energy, ...water]) {
            const svg = chart.querySelector("svg");
            checkSvg(svg, where);
            const units = svg.querySelectorAll(".metric-unit");
            [...chart.querySelectorAll(".metric-help-btn")].forEach((btn, i) => {
              const unit = rect(units[i]), help = rect(btn);
              check(unit.bottom <= help.top && fits(help, rect(chart)) &&
                Math.abs(unit.left + unit.width / 2 - help.left - help.width / 2) < 2, "Help position " + where);
            });
          }
        }
      }
      layouts[0].click();
      for (const bar of overview.querySelectorAll(".chapter-sticky-bar")) {
        const style = frame.contentWindow.getComputedStyle(bar);
        check(style.position === "sticky" && parseFloat(style.top) === doc.querySelector(".topbar").offsetHeight, "Sticky offset " + context);
        check(bar.querySelectorAll("select").length === 2 && bar.querySelector("h2"), "Sticky controls " + context);
        if (width >= 1280) check(bar.offsetHeight <= 86, "Tall chapter header " + context);
      }
      check(doc.querySelector("#po-water").textContent.includes(lang === "en" ? "Water System" : "水系统分析"), "Water " + context);
      const help = doc.querySelector(".metric-help-btn");
      help.focus();
      const popover = doc.querySelector("#metric-popover");
      const bounds = popover.getBoundingClientRect();
      check(!popover.hidden && bounds.left >= 0 && bounds.right <= width && bounds.top >= 0 && bounds.bottom <= 900,
        "Definition popover " + context);
      help.dispatchEvent(new frame.contentWindow.KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
      check(popover.hidden, "Escape " + context);
      doc.querySelector("#layer-project-overview details").open = true;
      check(doc.documentElement.scrollWidth === doc.documentElement.clientWidth, "Open definitions " + context);
    }
    if (!external && width === 1440) {
      click('[data-layer="overview"]');
      for (const tab of doc.querySelectorAll("#comparison-season-tabs button")) {
        tab.click();
        check(doc.documentElement.scrollWidth === doc.documentElement.clientWidth, `Dashboard overflows at ${context}`);
        for (const wrap of doc.querySelectorAll(".comparison-location-table")) {
          check(wrap.scrollWidth === wrap.clientWidth, `Equity table overflows at ${context}`);
        }
        for (const svg of doc.querySelectorAll("#comparison-pv svg")) {
          const labels = [...svg.querySelectorAll(".bar-value")];
          check(labels.length === 11, `PV labels missing at ${context}`);
          labels.forEach((label, i) => {
            const bounds = label.getBoundingClientRect();
            check(fits(bounds, svg.getBoundingClientRect()), `PV label clips at ${context}: ${label.textContent}`);
            check(labels.slice(0, i).every((other) => !intersect(bounds, other.getBoundingClientRect())),
              `PV labels overlap at ${context}: ${label.textContent}`);
          });
        }
      }
    }
    if (!external) await waitForLayer("summary");
    for (const control of doc.querySelectorAll("#tradeoff-metric-tabs button, #sens-tabs button")) {
      control.click();
      axes();
      swatches();
      for (const scroller of doc.querySelectorAll(".layer.active .chart-plot-scroll")) {
        if (width === 375) check(scroller.scrollWidth > scroller.clientWidth, `Missing horizontal scroll at ${context}`);
        check(scroller.parentElement.querySelector(":scope > .legend-row"), `Legend inside plot at ${context}`);
        check(scroller.parentElement.querySelector(":scope > .chart-tooltip"), `Tooltip inside plot at ${context}`);
        const labels = [...scroller.querySelectorAll('.bar-value:not([visibility="hidden"])')];
        labels.forEach((label, i) => {
          const bounds = label.getBoundingClientRect();
          check(fits(bounds, label.ownerSVGElement.getBoundingClientRect()), `Value label clips at ${context}`);
          check(labels.slice(0, i).every((other) => !intersect(bounds, other.getBoundingClientRect())),
            `Value labels overlap at ${context}`);
          check(frame.contentWindow.getComputedStyle(label).pointerEvents === "none", `Value label intercepts input at ${context}`);
        });
      }
    }
    for (const tab of doc.querySelectorAll(".tab-btn:not([hidden])")) {
      const layer = tab.dataset.layer;
      await waitForLayer(layer);
      check(doc.documentElement.scrollWidth === doc.documentElement.clientWidth, `Overflow in ${layer} at ${context}`);
      if (portal && layer === "spatial") {
        check(doc.querySelectorAll("#ctrl-spatial-layer option").length === 12, "Layer count " + context);
        check(doc.querySelectorAll(".spatial-compare canvas").length === 2, "Map count " + context);
      }
      if (layer === "temporal") click('#annual-mode-tabs [data-mode="thermal"]');
      for (const node of doc.querySelectorAll(".layer.active .flow-node")) {
        for (const label of node.querySelectorAll("text")) {
          const length = label.getBBox().width;
          check(label.getComputedTextLength() > 0 && length <= 216.5, `Workflow node text at ${context}: ${label.textContent} (${length}px)`);
        }
      }
      swatches();
      axes();
      if (lang === "en") {
        const active = doc.querySelector(".layer.active");
        const aria = [...active.querySelectorAll("[aria-label], [title]")].flatMap((node) =>
          [node.getAttribute("aria-label"), node.getAttribute("title")]);
        check(!/\p{Script=Han}/u.test([active.textContent, ...aria].join(" ")), `Han text in ${layer} at ${context}`);
      }
    }
  }
}
(async () => {
  const result = document.getElementById("result");
  try {
    for (const width of [375, 390, 768, 1024, 1280, 1440]) {
      const frame = document.createElement("iframe");
      frame.style.cssText = `width:${width}px;height:900px;display:block;border:0`;
      const loaded = new Promise((resolve) => frame.addEventListener("load", resolve, {once: true}));
      frame.src = "index.html?lang=zh";
      document.body.appendChild(frame);
      await loaded;
      await exercise(frame, width);
      frame.remove();
    }
  } catch (error) {
    checks.push(String(error.stack || error));
  }
  result.dataset.status = checks.length ? "failed" : "passed";
  result.textContent = checks.join("\n");
})();
</script>
""", encoding="utf-8")
    proc = subprocess.run(
        [browser, "--headless", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
         "--allow-file-access-from-files", f"--user-data-dir={tmp_path / 'browser-profile'}",
         "--virtual-time-budget=60000", "--dump-dom", runner.as_uri()],
        capture_output=True, text=True, timeout=120,
    )
    result = re.search(r'<output id="result" data-status="([^"]+)">(.*?)</output>', proc.stdout, re.DOTALL)
    assert proc.returncode == 0 and result, proc.stderr
    assert result[1] == "passed", result[2]


@pytest.fixture
def built_portal():
    output = dash.REPO_ROOT / dash.DEFAULT_INPUT.parent / "portal"
    if not (output / "data/core.json").is_file():
        pytest.skip("Run regional_dashboard --portal to generate the eight-scenario data")
    return output


_PORTAL_HARNESS = r"""
const change = (id, value) => get("#" + id).events.change({target: {value}});
const optionCount = (id) => (get("#" + id).innerHTML.match(/<option /g) || []).length;
const swap = (id) => get("#" + id).events.click();
const findAll = (node, tag) => descendants(node).filter((child) => child.tag === tag);
const canvases = (id) => findAll(get("#" + id), "canvas");
const idsIn = (id) => descendants(get("#" + id)).flatMap((n) => n.dataset.scenarioId || []);
const oneDomain = (maps, count) => {
  assert.equal(maps.length, count);
  const domains = new Set(maps.map((map) => map.attrs["data-domain"]));
  assert.equal(domains.size, 1);
  assert.ok([...domains][0].split(",").map(Number).every(Number.isFinite));
};
const loaded = async () => {
  await init();
  assert.equal(state.loadError, null);
  await portal.pending.get("spatial");
  assert.equal(portal.errors.size, 0);
};
const settle = async () => {
  await Promise.all(portal.pending.values());
  await Promise.all(state.inspRequests.values());
  assert.equal(portal.errors.size, 0);
};
const test = (run) => run().catch((error) => { console.error(error); process.exitCode = 1; });
"""


def test_portal_startup_matrix_definitions_and_technology(node, built_portal):
    run_study_harness(node, built_portal, _PORTAL_HARNESS + r"""
test(async () => {
  const file = respond;
  let release;
  respond = (url) => url.endsWith("spatial_overview.json") ? new Promise((resolve) => { release = resolve; }) : file(url);
  await init();
  assert.equal(state.loadError, null);
  assert.equal(state.layer, "project-overview");
  assert.equal(get("#tab-project-overview").attrs["aria-selected"], "true");
  assert.deepEqual(layers.filter((n) => n.classList.contains("active")).map((n) => n.id), ["layer-project-overview"]);
  assert.equal(get("#global-controls").hidden, true);
  assert.deepEqual(requests, ["data/core.json", "data/spatial_overview.json"]);
  assert.equal(canvases("po-comparison-maps").length, 0);
  for (const key of ["monthly", "pv", "comfort", "diurnal-rows", "location"]) assert.ok(chart("po-comparison-" + key));
  assert.equal(findAll(get("#po-matrix"), "svg").length, 24);
  release(await file(state.core.spatial_url));
  await settle();
  const {scenario_order: ids, metric_definitions: defs} = state.core;
  assert.equal(portal.extent.length, 1470);
  for (const id of ids) {
    const grids = getSpatialGrids(id);
    assert.equal(grids, getSpatialGrids(id));
    assert.equal(grids.length, id.startsWith("1") ? 1464 : 1466);
    const stock = state.core.scenarios[id].stock;
    assert.equal(grids.reduce((s, g) => s + g.n_buildings, 0), stock.n_buildings);
    for (const key of ["hp", "pv", "dh", "lr", "hr", "new", "renovated"])
      close(grids.reduce((s, g) => s + g[key + "_share"] * g.n_buildings, 0), stock[key + "_n"]);
    for (const key in portal.spatial.outcomes[id]) assert.ok(grids.every((g) => Number.isFinite(g[key])));
  }
  for (const en of [false, true]) {
    if (en) languages[1].events.click();
    const copy = translatedText.map((n) => n.textContent).join(" ");
    assert.ok(copy.includes(en ? "Water System" : "水系统分析"));
    assert.equal(document.documentElement.style["--topbar-h"], "117px");
    get(".topbar").offsetHeight = 146;
    windowEvents.resizeHeader();
    assert.equal(document.documentElement.style["--topbar-h"], "146px");
    get(".topbar").offsetHeight = 117;
    windowEvents.resizeHeader();
    for (const width of [375, 1440]) {
      sandbox.window.innerWidth = width;
      windowEvents.treeResize();
      const tree = chart("po-tree");
      assert.equal(tree.className, "scenario-tree");
      const labels = marks(tree, "text").map((n) => n.textContent);
      for (const label of en ? ["Lausanne 2050 Scenarios", "Stage 1 · Climate & Growth (×2)", "Stage 2 · Tech Diffusion (×2)",
        "Stage 3 · Occupancy (×2)", "8 Scenarios", "2% Worst-case (CH2025 GWL 2.5)", "1% BAU (TMYx)",
        "Purely Techno-Economic (TE)", "Socio-Technical (M1+M2+M3)", "Routine Occupancy", "Expanded WFH",
        "… same branching (×4 scenarios)", "… same split (×2 scenarios)"] :
        ["洛桑 2050 情景体系", "第 1 层 · 气候与人口 (×2)", "第 2 层 · 技术扩散 (×2)", "第 3 层 · 居民作息 (×2)",
        "共 8 种情景", "2% 最坏情景（CH2025 GWL 2.5）", "1% 照常发展（TMYx）", "纯经济性技术扩散 (TE)",
        "综合社会经济效应 (M1+M2+M3)", "常规作息", "扩大居家办公 (WFH)", "…… 同上分岔（×4 情景）", "…… 同上分岔（×2 情景）"])
        assert.ok(labels.includes(label), label);
      assert.deepEqual(marks(tree, "circle").map((n) => n.attrs.fill), ["#0b6e72", "#40648c"]);
      assert.ok(marks(tree, "path").some((n) => n.attrs["stroke-dasharray"] === "4 4"));
    }
    const matrix = get("#po-matrix");
    const matrixText = descendants(matrix).map((n) => n.textContent).join(" ");
    for (const token of ["↑ 2%", "↓ 1%", en ? "← Purely Techno-Economic (TE)" : "← 纯经济性技术扩散 (TE)", "(M1+M2+M3) →"])
      assert.ok(matrixText.includes(token), token);
    assert.ok(matrix.querySelector(".matrix-vertical") && matrix.querySelector(".matrix-origin"));
    assert.equal(descendants(matrix).filter((n) => n.className === "quadrant-heading").length, 4);
    assert.ok(copy.includes(en ? "Placeholder · Pending" : "Placeholder · 待接入"));
    assert.match(copy, en ? /domestic water consumption.*water reuse.*runoff.*flood risk/i : /生活用水量.*水回用率.*径流量.*内涝风险/);
    const definitions = get("#po-definitions").innerHTML;
    for (const [key, item] of Object.entries(defs)) {
      const visible = key !== "ev_peak_kw" && !key.endsWith("_flexibility_kwh_per_step");
      assert.equal(definitions.includes(item[en ? "definition_en" : "definition_zh"]), visible, key);
    }
    assert.doesNotMatch([copy, definitions, matrixText, get("#po-exclusions").textContent].join(" "),
      /\bEV\b|电动汽车|kWh\/15 min|×10³ kW|m³\/event/);
    assert.ok(definitions.includes("1 MW = 1,000 kW") && definitions.includes(en ? "35 h" : "35 小时"));
    for (const value of Object.values(state.core.primary_energy_profile.factors)) assert.ok(definitions.includes(String(value)));
    assert.equal(get("#po-exclusions").textContent, state.core.water[en ? "note_en" : "note_zh"]);
    assert.equal(optionCount("tech-ctx-left"), 4);
    assert.equal(optionCount("tech-ctx-right"), 4);
    const bars = findAll(get("#tech-bars"), "svg");
    assert.equal(bars.length, 2);
    for (const svg of bars) {
      assert.equal(svg.attrs.viewBox, "0 0 650 280");
      assert.equal(findAll(svg, "text").filter((n) => n.className === "bar-value").length, 14);
      assert.ok(marks(svg, "line").some((n) => n.attrs["data-dr-divider"] === "4"));
      for (const color of ["#66788b", "#0b6e72"]) assert.equal(findAll(svg, "rect").filter((n) => n.attrs.fill === color).length, 7);
    }
    const ticks = (svg) => marks(svg, "text").filter((n) => n.attrs["data-tick"]).map((n) => n.textContent);
    assert.deepEqual(ticks(bars[0]), ticks(bars[1]));
    assert.equal(get("#tech-metrics").children.length, 8);
    for (const btn of get("#tech-metrics").children) {
      btn.events.click();
      const maps = canvases("tech-maps");
      oneDomain(maps, 4);
      assert.ok(maps.every((m) => m.attrs["data-map-metric"] === btn.dataset.value && m.events.pointermove));
    }
    if (en) noHan();
  }
  assert.deepEqual([...portal.contexts], ["1pct_routine", "2pct_wfh"]);
  change("tech-ctx-left", "2pct_routine");
  swap("tech-ctx-swap");
  assert.deepEqual(get("#tech-bars").children.map((n) => n.dataset.scenarios),
    ["2pct_te_wfh 2pct_m1m2m3_wfh", "2pct_te_routine 2pct_m1m2m3_routine"]);
  assert.equal(requests.length, 2);
});
""", portal=True)


@pytest.mark.parametrize("layout", ["quad-3x2", "quad-2x3", "occ-lr", "occ-tb"])
def test_portal_matrix_layouts(node, built_portal, layout):
    run_study_harness(node, built_portal, _PORTAL_HARNESS + f"const layout = {json.dumps(layout)};" + r"""
test(async () => {
  await loaded();
  const group = "po-matrix-layout", matrix = get("#po-matrix");
  const {scenario_order: ids, metric_definitions: defs} = state.core;
  const quad = layout.startsWith("quad-");
  const colors = quad ? ["#40648c", "#0b6e72"] : ["#8ba6be", "#2c587c", "#e09866", "#b54826"];
  const count = colors.length;
  assert.deepEqual(buttons(group).map((b) => b.dataset.value), ["quad-3x2", "quad-2x3", "occ-lr", "occ-tb"]);
  pressed(group, "quad-3x2");
  const domains = descendants(matrix).filter((n) => n.className === "matrix-chart").slice(0, 6).map((n) => n.dataset.domain);
  assert.deepEqual(domains.map((d) => JSON.parse(d)), [
    [[0,125],[0,125]], [[0,200]], [[0,120]], [[0,100]], [[0,16],[0,100]], [[0,800],[0,0.2]],
  ]);
  click(group, layout);
  clickTab("overview");
  clickTab("project-overview");
  for (const en of [false, true]) {
    languages[+en].events.click();
    assert.equal(portal.matrixLayout, layout);
    assert.equal(matrix.dataset.layout, layout);
    pressed(group, layout);
    assert.equal(get("#" + group).attrs["aria-label"], en ? "Overview layout" : "总览布局");
    assert.deepEqual(buttons(group).map((b) => b.textContent), en
      ? ["4-Quadrant · 3×2", "4-Quadrant · 2×3", "Occupancy Left / Right", "Occupancy Top / Bottom"]
      : ["四象限 · 3行×2列", "四象限 · 2行×3列", "作息左右分栏", "作息上下分栏"]);
    const legend = get("#po-matrix-key").children;
    const labels = quad ? (en ? ["Routine occupancy", "Expanded WFH"] : ["常规作息", "扩大居家办公"])
      : (en ? ["1% BAU", "2% Worst-case"] : ["1% 照常发展", "2% 最坏情景"]).flatMap((name) =>
        [name + " · TE", name + " · M1+M2+M3"]);
    assert.deepEqual(legend.map((n) => n.textContent), [...labels, en ? "Water placeholder" : "水系统示意数据"]);
    assert.deepEqual(legend.slice(0, -1).map((n) => n.style["--swatch"]), colors);
    assert.equal(!!matrix.querySelector(".matrix-vertical"), quad);
    assert.equal(!!matrix.querySelector(".matrix-origin"), quad);
    assert.equal(findAll(matrix, "svg").length, quad ? 24 : 12);
    const panels = findAll(matrix, "section");
    assert.equal(panels.length, quad ? 4 : 2);
    assert.ok(panels.every((p) => p.className === (quad ? "quadrant" : "matrix-panel")));
    assert.deepEqual(panels.flatMap((p) => p.dataset.scenarios.split(" ")), quad ? [...ids.slice(4), ...ids.slice(0, 4)]
      : [...ids.filter((id) => id.endsWith("_routine")), ...ids.filter((id) => id.endsWith("_wfh"))]);
    if (!quad) {
      assert.deepEqual(panels.map((p) => p.children[0].textContent), en
        ? ["Routine Occupancy", "Expanded WFH"] : ["常规作息", "扩大居家办公 (WFH)"]);
    }
    for (const panel of panels) {
      const scenarios = panel.dataset.scenarios.split(" ");
      const charts = descendants(panel).filter((n) => n.className === "matrix-chart");
      assert.deepEqual(charts.map((n) => +n.dataset.chart), layout === "quad-3x2" ? [0,1,2,3,4,5] : [0,2,4,1,3,5]);
      for (const chart of charts) {
        const i = +chart.dataset.chart;
        assert.equal(chart.dataset.domain, domains[i]);
        const svg = findAll(chart, "svg")[0];
        assert.equal(svg.attrs["data-domain"], domains[i]);
        const texts = marks(svg, "text");
        const values = texts.filter((n) => n.className === "bar-value");
        const units = texts.filter((n) => n.className === "metric-unit");
        const expected = [[en ? "kWh/m²·yr" : "kWh/m²·年", "MW", "MW"], [en ? "L/cap·d" : "L/人·日"],
          ["%", "%"], ["%"], ["MWh/h", "MWh/h", "%", "%"], ["m³", "m"]][i];
        assert.deepEqual(units.map((n) => n.textContent), expected.map((unit) => "(" + unit + ")"));
        const split = [1, -1, -1, -1, 2, 1][i];
        assert.equal(marks(svg, "line").filter((n) => n.className === "matrix-divider" && n.attrs["stroke-dasharray"]).length, +(split > 0));
        units.forEach((n, j) => assert.equal(n.attrs.fill, split > 0 && j >= split ? "#906225" : "#354b4d"));
        const bars = marks(svg, "rect").filter((r) => r.attrs["data-scenario"]);
        assert.equal(bars.length, expected.length * count);
        assert.ok(bars.every((r) => r.attrs["data-metric"] !== "ev_peak_kw"));
        assert.equal(values.length, bars.length);
        const width = +svg.attrs.viewBox.split(" ")[2];
        values.forEach((label, j) => {
          // Reserve at least 24 SVG units for a four-character decimal in every layout.
          assert.ok(+label.attrs.x >= 12 && +label.attrs.x <= width - 12);
          if (j) assert.ok(label.attrs.x - values[j - 1].attrs.x >= 24);
        });
        bars.forEach((bar, j) => {
          const key = bar.attrs["data-metric"], value = +bar.attrs["data-value"];
          const label = values[j], id = scenarios[j % count];
          assert.equal(bar.attrs["data-scenario"], id);
          assert.equal(bar.attrs.fill, colors[j % count]);
          const title = findAll(bar, "title")[0].textContent;
          assert.ok(title.includes(state.core.scenarios[id][en ? "label_en" : "label_zh"]));
          assert.ok(title.includes(defs[key][en ? "label_en" : "label_zh"]));
          assert.ok(title.includes(value.toFixed(2) + " " + expected[Math.floor(j / count)]));
          if (key === "heating_cooling_primary_energy_kwh_m2_yr") assert.match(title, en ? /Heating .*cooling/ : /供暖 .*制冷/);
          if (key === "annual_pv_demand_ratio") assert.match(title, /C\/G/);
          const kpis = state.core.scenarios[bar.attrs["data-scenario"]].kpis;
          if (key.endsWith("_peak_kw")) close(value, kpis[key] / 1000);
          if (key.endsWith("_mwh_per_h")) close(value, kpis[key.replace("mwh_per_h", "kwh_per_step")] * 4 / 1000);
          assert.equal(label.textContent, value.toFixed(key === "flood_depth_m" ? 2 : i % 2 || value >= 100 ? 0 : 1));
          assert.ok(+label.attrs.y < +bar.attrs.y && +label.attrs.y > 14);
          close(+label.attrs.x, +bar.attrs.x + bar.attrs.width / 2);
          assert.equal(units[Math.floor(j / count)].attrs["data-metric"], key);
        });
        if (i % 2) {
          assert.equal(findAll(svg, "pattern").length, 1);
          assert.equal(descendants(chart).find((n) => n.className === "placeholder").textContent,
            en ? "Placeholder · Water" : "Placeholder · 示意数据");
          assert.equal(marks(svg, "rect").filter((r) => r.attrs.fill.startsWith("url(#hatch-")).length, bars.length);
          const readings = ({1:["140"], 3:["15"], 5:["625","0.10"]})[i];
          assert.deepEqual(values.map((n) => n.textContent), readings.flatMap((v) => Array(count).fill(v)));
        }
        const buttons = findAll(chart, "button");
        assert.equal(buttons.length, bars.length / count);
        for (const btn of buttons) {
          assert.equal(btn.className, "metric-help-btn");
          assert.equal(btn.type, "button");
          assert.ok(btn.attrs["aria-label"]);
          assert.equal(btn.attrs["aria-describedby"], "metric-popover");
          for (const action of ["focus", "pointerenter", "click"]) {
            btn.events[action]();
            const tip = get("#metric-popover");
            assert.equal(tip.hidden, false);
            assert.ok(tip.innerHTML.includes(defs[btn.dataset.metric][en ? "definition_en" : "definition_zh"]));
            windowEvents.keydown({key: "Escape"});
            assert.equal(tip.hidden, true);
          }
        }
      }
    }
    const barTip = (key) => {
      findAll(panels[0], "rect").find((n) => n.attrs["data-metric"] === key).events.pointerenter();
      return get("#metric-popover").innerHTML;
    };
    assert.match(barTip("heating_cooling_primary_energy_kwh_m2_yr"), en ? /Heating .*cooling/ : /供暖 .*制冷/);
    assert.match(barTip("hp_peak_kw"), en ? /MW.*dwelling.*building/ : /MW.*每户.*每栋/);
    assert.doesNotMatch(barTip("hp_peak_kw"), /EV|电动汽车/);
    assert.match(barTip("annual_pv_demand_ratio"), /C\/G/);
    assert.doesNotMatch(descendants(matrix).map((n) => n.textContent).join(" "),
      /\bEV\b|电动汽车|kWh\/15 min|×10³ kW|m³\/event/);
    if (en) noHan();
  }
  languages[0].events.click();
  pressed(group, layout);
  assert.equal(matrix.dataset.layout, layout);
  click(group, "quad-3x2");
  assert.equal(get("#po-matrix-key").children.length, 3);
  assert.equal(findAll(matrix, "svg").length, 24);
});
""", portal=True)


def test_portal_all_pairs_and_fixed_legacy(node, built_portal):
    run_study_harness(node, built_portal, _PORTAL_HARNESS + r"""
test(async () => {
  await loaded();
  const ids = state.core.scenario_order;
  const fixed = state.core.legacy_pair;
  assert.deepEqual([...portal.pair], fixed);
  assert.equal(optionCount("po-pair-a"), 8);
  assert.equal(optionCount("po-pair-b"), 8);
  for (const id of ["water-pair-a", "water-pair-b"]) assert.equal(optionCount(id), 8);
  assert.deepEqual(idsIn("water-summary"), fixed);
  change("water-pair-a", ids[0]);
  change("water-pair-b", ids[1]);
  swap("water-pair-swap");
  assert.deepEqual(idsIn("water-summary"), [ids[1], ids[0]]);
  assert.deepEqual([...portal.pair], fixed);
  let count = 0;
  for (let i = 0; i < ids.length; i++) for (let j = i+1; j < ids.length; j++) {
    if (portal.pair[1] === ids[i]) swap("po-pair-swap");
    change("po-pair-a", ids[i]);
    change("po-pair-b", ids[j]);
    for (const pair of [[ids[i], ids[j]], [ids[j], ids[i]]]) {
      if (pair[0] === ids[j]) swap("po-pair-swap");
      assert.deepEqual([...portal.pair], pair);
      assert.ok(get("#po-pair-a").innerHTML.includes('value="' + pair[1] + '" disabled'));
      assert.ok(get("#po-pair-b").innerHTML.includes('value="' + pair[0] + '" disabled'));
      for (const key of ["banner", "monthly", "pv", "comfort", "maps", "location"])
        assert.deepEqual(idsIn("po-comparison-" + key), pair, key);
      assert.deepEqual(idsIn("po-comparison-diurnal-rows"), [...pair, ...pair, ...pair]);
      const expectedWeather = pair.map((id) => id.startsWith("1") ? "洛桑机场 TMYx" : "按 CH2025 GWL 2.5（Pully）调整的洛桑机场 TMYx");
      assert.ok(get("#po-comparison-weather").textContent.includes("情景 A 气象数据为 " + expectedWeather[0] + "，情景 B 为 " + expectedWeather[1]));
      for (const id of pair) {
        const data = state.core.scenarios[id];
        assert.ok(get("#po-comparison-annual").innerHTML.includes(data.short_zh));
        assert.ok(get("#po-comparison-annual").innerHTML.includes((data.summary.annual_baseline.total.total_electric_mwh_e / 1000).toFixed(1)));
      }
      oneDomain(canvases("po-comparison-maps"), 2);
      count++;
    }
  }
  assert.equal(count, 56);
  for (const en of [false, true]) {
    if (en) languages[1].events.click();
    for (const prefix of ["po-", ""]) {
      clickTab(prefix ? "project-overview" : "overview");
      assert.deepEqual(idsIn(prefix + "comparison-banner"), prefix ? [...portal.pair] : fixed);
      for (const week of ["winter", "spring", "summer"]) {
        click(prefix + "comparison-season-tabs", week);
        const temp = get("#" + prefix + "comparison-diurnal-rows").children[2];
        const legend = legendText(temp.children.at(-1));
        assert.ok(legend.includes(week === "summer" ?
          (en ? "District-heated buildings (no cooling)" : "区域供热建筑均温（无制冷）") :
          (en ? "District-heated buildings (staggered case)" : "区域供热建筑均温（2h 错峰）")));
        for (const svg of findAll(temp.children[1], "svg")) {
          assert.deepEqual(marks(svg, "polyline").map((n) => n.attrs.stroke), ["#5a6f72","#0b6e72","#b87a1c"]);
        }
      }
      for (const btn of buttons(prefix + "comparison-map-tabs")) {
        btn.events.click();
        const maps = canvases(prefix + "comparison-maps");
        oneDomain(maps, 2);
        assert.ok(maps.every((m) => m.attrs["data-map-metric"] === btn.dataset.value));
      }
      assert.equal(get("#global-controls").hidden, true);
      if (en) noHan();
    }
  }
  assert.equal(requests.length, 2);
});
""", portal=True)


def test_portal_dual_spatial_hit_testing_and_scenario_drilldown(node, built_portal):
    run_study_harness(node, built_portal, _PORTAL_HARNESS + r"""
test(async () => {
  await loaded();
  clickTab("spatial");
  assert.equal(get("#global-controls").hidden, true);
  assert.equal(optionCount("ctrl-spatial-a"), 8);
  assert.equal(optionCount("ctrl-spatial-b"), 8);
  assert.deepEqual([...portal.mapPair], state.core.legacy_pair);
  change("ctrl-spatial-a", "1pct_te_routine");
  swap("ctrl-spatial-swap");
  assert.deepEqual([...portal.mapPair], ["2pct_m1m2m3_wfh", "1pct_te_routine"]);
  const [a, b] = portal.mapPair.map(getSpatialGrids);
  const index = new Map(b.map((g) => [cellKey(g), g]));
  const grids = [...a, ...b];
  const xs = portal.spatial.geo.grid_x, ys = portal.spatial.geo.grid_y;
  const nx = Math.max(...xs) - Math.min(...xs) + 1, ny = Math.max(...ys) - Math.min(...ys) + 1;
  const pointer = (g) => {
    const px = Math.min((640 - 56) / nx, (244 - 74) / ny);
    return {clientX: (640 - nx * px)/2 + (g.grid_x - Math.min(...xs) + .5)*px,
      clientY: (244 - ny * px)/2 - 4 + (Math.max(...ys) - g.grid_y + .5)*px};
  };
  const maps = () => [...canvases("spatial-a"), ...canvases("spatial-b")];
  const cell = a.find((g) => index.has(cellKey(g)) && g.hp_share !== index.get(cellKey(g)).hp_share);
  const sidebar = get("#dual-cell");
  for (const canvas of maps()) {
    canvas.events.pointermove(pointer(cell));
    assert.ok(maps().every((map) => map.dataset.hovered === cellKey(cell)));
    canvas.events.pointerleave();
    assert.ok(maps().every((map) => !map.dataset.hovered));
    canvas.events.click(pointer(cell));
    assert.equal(sidebar.dataset.cell, cellKey(cell));
    assert.ok(maps().every((map) => map.dataset.pinned === cellKey(cell)));
  }
  languages[1].events.click();
  const delta = (index.get(cellKey(cell)).hp_share * 100 - cell.hp_share * 100);
  assert.ok(sidebar.innerHTML.includes((delta >= 0 ? "+" : "") + delta.toFixed(2) + " pp"));
  assert.match(sidebar.innerHTML, /Δ \(B − A\).*Buildings.*Dwellings.*Renovation.*Sampled.*Fallback/s);
  assert.equal(Object.keys(spatialSpecs()).length, 12);
  for (const [key, spec] of Object.entries(spatialSpecs())) {
    change("ctrl-spatial-layer", key);
    oneDomain(maps(), 2);
    const values = grids.map(spec.get).sort((x, y) => x-y);
    const domain = key.endsWith("_share") ? [0,100] : [Math.min(0, values[0]), values[Math.floor(values.length * .96)]];
    assert.deepEqual(maps()[0].attrs["data-domain"].split(",").map(Number), domain);
    assert.ok(maps().every((map) => map.dataset.pinned === cellKey(cell)));
    assert.equal(sidebar.dataset.cell, cellKey(cell));
  }
  const absent = a.find((g) => !index.has(cellKey(g)));
  maps()[0].events.click(pointer(absent));
  assert.match(sidebar.innerHTML, /No stock in this scenario.*Δ \(B − A\)<\/dt><dd>—/s);
  for (const control of ["boundaries", "sampled-only"])
    get("#ctrl-spatial-" + control).events.change({target: {checked: control === "sampled-only"}});
  const target = state.core.scenarios[portal.mapPair[1]].inspector_egids[0];
  const selected = b.find((g) => g.sampled_egids.includes(target));
  maps()[1].events.click(pointer(selected));
  assert.equal(requests.length, 2);
  const link = findAll(sidebar, "button").find((btn) => btn.dataset.scenario === portal.mapPair[1] && btn.dataset.egid === target);
  link.events.click();
  await settle();
  assert.equal(state.layer, "inspector");
  assert.equal(state.scenario, portal.mapPair[1]);
  assert.equal(get("#ctrl-scenario").value, state.scenario);
  assert.equal(state.inspectorRecord.meta.egid, target);
  assert.equal(requests.at(-1), state.core.scenarios[state.scenario].inspectors_dir + "/" + target + ".json");
  noHan();
});
""", portal=True)


def test_portal_lazy_loading_races_and_all_english_tabs(node, built_portal):
    run_study_harness(node, built_portal, _PORTAL_HARNESS + r"""
test(async () => {
  await loaded();
  const entries = state.core.scenarios, ids = state.core.scenario_order;
  const [s1, s2] = state.core.legacy_pair;
  const file = respond;
  let releaseDetail;
  respond = (url) => url === entries[s1].detail_url ? new Promise((resolve) => { releaseDetail = resolve; }) : file(url);
  clickTab("summary");
  assert.equal(optionCount("ctrl-scenario"), 8);
  await change("ctrl-scenario", "2pct_wfh");
  assert.equal(state.scenario, s2);
  const summary = get("#overview-kpis").innerHTML;
  releaseDetail(await file(entries[s1].detail_url));
  await settle();
  assert.equal(get("#overview-kpis").innerHTML, summary);
  await change("ctrl-scenario", "1pct_base");
  assert.equal(state.scenario, s1);
  assert.notEqual(get("#overview-kpis").innerHTML, summary);

  // Both real rosters include this EGID. Delay A until B has rendered.
  const egid = entries[s1].inspector_egids.find((id) => entries[s2].inspector_egids.includes(id));
  assert.ok(egid);
  const delayed = entries[s1].inspectors_dir + "/" + egid + ".json";
  let release;
  respond = (url) => url === delayed ? new Promise((resolve) => { release = resolve; }) : file(url);
  clickTab("inspector");
  const first = loadAndRenderInspector(egid);
  await change("ctrl-scenario", s2);
  await loadAndRenderInspector(egid);
  const record = state.inspectorRecord;
  assert.equal(record, state.inspCache.get(s2 + ":" + egid));
  release(await file(delayed));
  await first;
  assert.equal(state.inspectorRecord, record);
  assert.notEqual(state.inspCache.get(s1 + ":" + egid), record);
  assert.equal(requests.filter((url) => url === delayed).length, 1);
  assert.ok(!requests.includes(state.core.methods_url) && !requests.includes(state.core.validation_url));
  for (const tab of tabs) {
    clickTab(tab.dataset.layer);
    await settle();
  }
  languages[1].events.click();
  await settle();
  noHan();
  for (const tab of tabs) {
    const layer = tab.dataset.layer;
    clickTab(layer);
    await settle();
    assert.equal(state.layer, layer);
    assert.equal(get("#layer-" + layer).hidden, false);
    const detail = ["summary", "temporal", "inspector"].includes(layer);
    assert.equal(get("#global-controls").hidden, !detail);
    if (detail) for (const id of ids) {
      await change("ctrl-scenario", id);
      await settle();
      assert.equal(state.scenario, id);
      assert.equal(state.buildingsByEgid.size, entries[id].summary.meta.sample_buildings);
      if (layer === "inspector") {
        assert.equal(state.inspectorRecord, state.inspCache.get(id + ":" + state.inspEgid));
        assert.ok(get("#inspector-count").textContent.includes(String(entries[id].inspector_egids.length)));
      }
      noHan();
    }
    noHan();
  }
  for (const url of [state.core.methods_url, state.core.validation_url, ...ids.map((id) => entries[id].detail_url)])
    assert.equal(requests.filter((path) => path === url).length, 1, url);
});
""", portal=True)


@pytest.fixture(scope="module")
def built_public_portal(tmp_path_factory):
    from urban_energy.study.regional_scenarios import BUNDLE, SCENARIO_SPECS

    study = dash.REPO_ROOT / dash.DEFAULT_INPUT.parent
    if not all((study / spec.directory / BUNDLE).is_file() for spec in SCENARIO_SPECS.values()):
        pytest.skip("Requires the eight Lausanne simulation bundles")
    output = tmp_path_factory.mktemp("release") / "portal_public"
    stats = dash.build_portal(study, output, public=True)
    assert stats["scenario_count"] == 8 and stats["grid_count"] == 1470
    assert stats["inspector_count"] == 0
    return output


_PUBLIC_BANNED = (
    r"[\u4e00-\u9fff]|M1\+M2\+M3|\b(?:TE|HT|M1|M2|M3|EV)\b|HERUS|PopSynth|[Pp]laceholder|[Ii]llustrative|"
    r"16 (?:pilot|Lausanne)|donor|21-day|direct_2h_staggered|Cluster 0|A0 → A4|Legacy Overview|"
    r"file://|/home/zhang/|\.csv\b|propagator_parity|WCC α|LR *\+ *HR|\bBAU\b|Worst-case|\bTMYx\b"
)


def test_public_release_files_and_copy(built_public_portal):
    output = built_public_portal
    html = (output / "index.html").read_text()
    assert '<html lang="en" class="portal public">' in html
    assert "<title>Lausanne 2050 Residential Energy &amp; Demand Response</title>" in html
    assert "Technology Diffusion · Economic-Only vs. Behavioral + Social" in html
    assert "data-i18n" not in html
    assert "Provisional" in html and "Preliminary · Updating" in html
    assert "32,146 buildings, 151,293 dwellings" in html and "40,705 buildings, 195,464 dwellings" in html
    assert "Lausanne 2050 synthetic building stock" in html and html.count("<dt>Release status</dt>") == 1
    parsed = DashboardMarkup()
    parsed.feed(html)
    assert {path.relative_to(output).as_posix() for path in output.rglob("*")} == {
        "index.html", "styles.css", "app.js", "data", "data/core.json", "data/spatial_overview.json",
    }
    assert (output / "data").is_dir()
    assert not any(a.get("role") == "tab" for _, a in parsed.tags)
    classes = {name for _, a in parsed.tags for name in a.get("class", "").split()}
    assert {"nav-strip", "tab-groups", "tab-btn"}.isdisjoint(classes)
    ids = [a["id"] for _, a in parsed.tags if "id" in a]
    assert [key for key in ids if key.startswith("layer-")] == ["layer-project-overview"]
    assert {"global-controls", "ctrl-scenario", "ctrl-week", "ctrl-arm"}.isdisjoint(ids)
    assert "Study setup &amp; data sources" in html and "Metric definitions, formulas and primary energy factors" in html
    assert len(ids) == len(set(ids))
    assert {"lang-switch", "validation-ablation", "validation-ablation-note", "comparison-banner"}.isdisjoint(ids)
    assert "po-comparison-banner" in ids
    for b in parsed.controls["po-matrix-layout"]:
        active = b["data-value"] == "quad-2x3"
        assert (b["aria-pressed"] == "true") == ("active" in b["class"].split()) == active
    for tag, attrs in parsed.tags:
        if tag == "link" and attrs.get("rel") == "icon":
            assert attrs["href"] == "data:,"
            continue
        for key in ("href", "src"):
            if key in attrs:
                assert (output / attrs[key]).is_file()
    core = json.loads((output / "data/core.json").read_bytes())
    assert core["release"] == "public"
    for scenario in core["scenarios"].values():
        low, routine = scenario["growth"] == "1pct", scenario["occupancy"] == "routine"
        tech = "Economic-Only" if scenario["technology"] == "te" else "Behavioral + Social"
        full = "1% Growth · Moderate Climate" if low else "2% Growth · High Warming (+2.5°C, ~RCP 6)"
        short = "1% Moderate" if low else "2% High Warming (~RCP 6)"
        assert scenario["label_en"] == f"{full} · {tech} · {'Routine' if routine else 'Expanded WFH'}"
        assert scenario["short_en"] == f"{short} · {tech} · {'Routine' if routine else 'WFH'}"
        assert {"detail_url", "inspectors_dir", "inspector_egids"}.isdisjoint(scenario)
    assert {"methods_url", "validation_url"}.isdisjoint(core)
    assert core["spatial_url"] == "data/spatial_overview.json"
    assert "Preliminary results — actively updated." in core["water"]["note_en"]
    for file in output.rglob("*"):
        assert not file.is_symlink()
        if file.is_dir():
            continue
        assert file.is_file()
        text = file.read_text()
        assert not _HAN.search(text), file
        match = re.search(_PUBLIC_BANNED, text)
        assert not match, (file, match.group())


def test_public_overview_layouts_chapters_and_routes(node, built_public_portal):
    run_study_harness(node, built_public_portal, _PORTAL_HARNESS + f"const banned = new RegExp({json.dumps(_PUBLIC_BANNED)});" + r"""
const copyOf = (node) => [node.textContent, node.innerHTML, node.title, node.attrs["aria-label"],
  ...node.children.map(copyOf)].join(" ");
const audit = () => {
  noHan();
  for (const [id, node] of nodes) {
    const copy = copyOf(node);
    const match = banned.exec(copy);
    if (match) assert.fail(id + " " + copy.slice(Math.max(0, match.index-40), match.index+80));
  }
};
test(async () => {
  sandbox.window.location.href = "http://localhost/?lang=zh#layer-summary";
  await loaded();
  assert.equal(document.documentElement.lang, "en");
  assert.equal(state.lang, "en");
  assert.equal(state.layer, "project-overview");
  assert.equal(document.querySelector("#lang-switch"), null);
  assert.equal(tabs.length, 0);
  assert.equal(layers.length, 1);
  for (const name of ["overview", "summary", "method-thermal", "method-nonhvac", "method-dr",
                      "spatial", "temporal", "inspector", "validation", "unknown"]) {
    assert.equal(document.querySelector("#layer-" + name), null);
    sandbox.window.location.href = "http://localhost/?lang=zh#" + name;
    windowEvents.hashchange();
    assert.equal(state.layer, "project-overview");
    assert.equal(layers[0].hidden, false);
    assert.ok(layers[0].classList.contains("active"));
  }
  assert.match(get("#po-definitions").innerHTML, /1 MW = 1,000 kW/);
  const group = "po-matrix-layout";
  assert.equal(portal.matrixLayout, "quad-2x3");
  pressed(group, "quad-2x3");
  assert.equal(optionCount("po-pair-a"), 8);
  assert.equal(buttons(group).length, 4);
  for (const id of state.core.scenario_order) {
    change("po-pair-a", id);
    audit();
  }
  assert.match(copyOf(get("#po-comparison-banner")), /Expanded WFH target 65%/);
  assert.match(copyOf(get("#tech-legend")), /Economic-Only.*Behavioral \+ Social/);
  assert.match(copyOf(get("#tech-maps")), /Behavioral \+ Social/);
  for (const width of [1300, 959, 375]) {
    sandbox.window.innerWidth = width;
    windowEvents.treeResize();
    const tree = chart("po-tree");
    assert.match(copyOf(tree), /High Warming \(\+2.5°C, ~RCP 6\)/);
    const boxes = marks(tree, "rect");
    const labels = marks(tree, "text").filter(n => n.className.startsWith("tree-label"));
    assert.equal(labels.length, boxes.length);
    labels.forEach((label, i) => {
      const box = boxes[i].attrs, half = label.getComputedTextLength()/2;
      assert.ok(+label.attrs.x - half >= +box.x + 6 && +label.attrs.x + half <= +box.x + +box.width - 6,
        label.textContent);
    });
    for (const layout of ["quad-3x2", "quad-2x3", "occ-lr", "occ-tb"]) {
      click(group, layout);
      pressed(group, layout);
      const matrix = get("#po-matrix"), quad = layout.startsWith("quad");
      assert.equal(matrix.dataset.layout, layout);
      assert.match(copyOf(matrix), /Preliminary · Updating/);
      assert.match(copyOf(get("#po-matrix-key")), /Water \(provisional\)/);
      if (quad) {
        for (const text of ["← Economic-Only", "Behavioral + Social →", "↑ 2% Growth · High Warming (+2.5°C, ~RCP 6)",
          "↓ 1% Growth · Moderate Climate", "1% Moderate Climate · Economic-Only",
          "2% High Warming (~RCP 6) · Behavioral + Social"]) assert.ok(copyOf(matrix).includes(text), text);
      } else {
        assert.deepEqual(get("#po-matrix-key").children.slice(0,4).map(n => n.textContent),
          ["1% Moderate", "2% High Warming (~RCP 6)"].flatMap(c => [c+" · Economic-Only", c+" · Behavioral + Social"]));
      }
      const charts = findAll(matrix, "svg");
      assert.equal(charts.length, quad ? 24 : 12);
      for (const svg of charts) {
        const [,,w,h] = svg.attrs.viewBox.split(" ").map(Number);
        const values = marks(svg, "text").filter(n => n.className === "bar-value");
        values.forEach(({attrs: {x, y}}, i) => {
          assert.ok(+x >= 12 && +x <= w-12 && +y > 14 && +y < h-14);
          if (i) assert.ok(x - values[i-1].attrs.x >= 24);
        });
      }
      const tip = get("#metric-popover");
      const bar = findAll(matrix, "rect").find(n => n.attrs["data-metric"] === "hp_peak_kw");
      bar.events.pointerenter();
      assert.ok(!tip.hidden && /MW.*dwelling.*building/.test(tip.innerHTML));
      bar.events.pointerleave();
      assert.ok(tip.hidden);
      for (const help of findAll(matrix, "button")) {
        help.events.focus();
        assert.ok(!tip.hidden && tip.innerHTML.includes(state.core.metric_definitions[help.dataset.metric].definition_en));
        windowEvents.keydown({key: "Escape"});
        assert.ok(tip.hidden);
      }
      audit();
    }
  }
  const ids = state.core.scenario_order;
  for (const side of ["left", "right"]) assert.equal(optionCount("tech-ctx-" + side), 4);
  change("tech-ctx-left", "1pct_wfh");
  change("tech-ctx-right", "2pct_routine");
  swap("tech-ctx-swap");
  assert.deepEqual([...portal.contexts], ["2pct_routine", "1pct_wfh"]);
  const bars = findAll(get("#tech-bars"), "svg");
  assert.equal(bars.length, 2);
  for (const svg of bars) assert.equal(findAll(svg, "text").filter(n => n.className === "bar-value").length, 14);

  // Hit the center of a populated 250 m cell in the harness's 640 x 244 map stage.
  const {grid_x: xs, grid_y: ys} = portal.spatial.geo;
  const nx = Math.max(...xs) - Math.min(...xs) + 1, ny = Math.max(...ys) - Math.min(...ys) + 1;
  const px = Math.min((640 - 56) / nx, (244 - 74) / ny);
  const i = portal.spatial.growth["1pct"].n_buildings.findIndex((n, i) => n && portal.spatial.growth["2pct"].n_buildings[i]);
  const pointer = {clientX: (640 - nx * px)/2 + (xs[i] - Math.min(...xs) + .5)*px,
    clientY: (244 - ny * px)/2 - 4 + (Math.max(...ys) - ys[i] + .5)*px};
  const checkMaps = (id, controls, count) => {
    for (const button of controls) {
      button.events.click();
      assert.equal(button.attrs["aria-pressed"], "true");
      oneDomain(canvases(id), count);
      const stages = descendants(get("#" + id)).filter(n => n.classList.contains("map-stage"));
      assert.equal(stages.length, count);
      for (const stage of stages) {
        const canvas = findAll(stage, "canvas")[0], tip = stage.querySelector(".chart-tooltip");
        assert.equal(canvas.attrs["data-map-metric"], button.dataset.value);
        canvas.events.pointermove(pointer);
        assert.ok(!tip.hidden && tip.innerHTML.includes("Cell " + xs[i] + ", " + ys[i]));
        canvas.events.pointerleave();
        assert.ok(tip.hidden);
      }
    }
  };
  assert.equal(get("#tech-metrics").children.length, 8);
  checkMaps("tech-maps", get("#tech-metrics").children, 4);
  for (const prefix of ["po-pair", "water-pair"]) {
    for (const side of ["a", "b"]) assert.equal(optionCount(prefix + "-" + side), 8);
    change(prefix + "-a", ids[2]);
    change(prefix + "-b", ids[3]);
    swap(prefix + "-swap");
  }
  assert.deepEqual(idsIn("water-summary"), [ids[3], ids[2]]);
  for (const mode of ["heating", "electric"]) {
    click("po-comparison-energy-tabs", mode);
    pressed("po-comparison-energy-tabs", mode);
    assert.equal(portal.comparison.energy, mode);
    assert.ok(chart("po-comparison-monthly"));
    assert.ok(get("#po-comparison-annual").innerHTML.includes(state.core.scenarios[ids[3]].short_en));
  }
  for (const week of ["spring", "summer", "winter"]) {
    click("po-comparison-season-tabs", week);
    pressed("po-comparison-season-tabs", week);
    assert.equal(portal.comparison.week, week);
    for (const key of ["monthly", "pv", "comfort", "location"]) {
      assert.deepEqual(idsIn("po-comparison-" + key), [ids[3], ids[2]]);
      assert.equal(findAll(get("#po-comparison-" + key), "svg").length, 2);
    }
    assert.equal(findAll(get("#po-comparison-diurnal-rows"), "svg").filter(n => n.attrs["data-diurnal"]).length, 6);
    const tables = descendants(get("#po-comparison-location")).filter(n => n.classList.contains("comparison-location-table"));
    assert.equal(tables.length, 2);
    for (const table of tables) assert.match(table.innerHTML, /Urban[\s\S]+Intermediate[\s\S]+Rural/);
    audit();
  }
  assert.equal(buttons("po-comparison-map-tabs").length, 6);
  checkMaps("po-comparison-maps", buttons("po-comparison-map-tabs"), 2);
  await settle();
  assert.deepEqual(requests, ["data/core.json", "data/spatial_overview.json"]);
});
""", portal=True, public=True)


def test_public_matrix_and_chapter_svg_text_bounds(node, built_public_portal):
    """Check the generated SVG coordinates with actual font advances even without a browser."""
    image_font = pytest.importorskip("PIL.ImageFont")
    if not shutil.which("fc-match"):
        pytest.skip("fontconfig is required to resolve the matrix's Arial fallback")
    fonts = {}
    for bold in (False, True):
        family = "Arial:style=Bold" if bold else "Arial"
        path = subprocess.check_output(["fc-match", "-f", "%{file}", family], text=True)
        fonts[bold] = image_font.truetype(path, 100)
    charts = run_study_harness(node, built_public_portal, _PORTAL_HARNESS + r"""
test(async () => {
  await loaded();
  const charts = [];
  for (const width of [375, 1300]) {
    sandbox.window.innerWidth = width;
    for (const layout of ["quad-3x2", "quad-2x3", "occ-lr", "occ-tb"]) {
      click("po-matrix-layout", layout);
      for (const svg of findAll(get("#po-matrix"), "svg")) {
        charts.push([layout, svg.attrs.viewBox,
          marks(svg, "text").map(n => [n.textContent, n.attrs]),
          marks(svg, "line").filter(n => n.className === "matrix-divider").map(n => +n.attrs.x1)]);
      }
    }
  }
  const capture = (id) => {
    for (const svg of findAll(get("#" + id), "svg")) {
      const labels = findAll(svg, "text").filter(n => n.attrs.visibility !== "hidden");
      if (labels.length) charts.push([id, svg.attrs.viewBox, labels.map(n => [n.textContent, n.attrs]), []]);
    }
  };
  capture("tech-bars");
  for (const mode of ["electric", "heating"]) {
    click("po-comparison-energy-tabs", mode);
    capture("po-comparison-monthly");
  }
  for (const week of ["winter", "spring", "summer"]) {
    click("po-comparison-season-tabs", week);
    for (const id of ["pv", "comfort", "diurnal-rows", "location"]) capture("po-comparison-" + id);
  }
  console.log(JSON.stringify(charts));
});
""", portal=True, public=True)
    for layout, view, labels, dividers in json.loads(charts):
        _, _, width, height = map(float, view.split())
        bounds = []
        for text, attrs in labels:
            kind = attrs.get("class")
            if layout.startswith(("quad-", "occ-")):
                size = 10.5 if layout == "quad-2x3" else 11
            elif kind == "axis-title" or (kind == "bar-value" and layout in {"po-comparison-pv", "tech-bars"}):
                size = 10
            elif kind in {"bar-category", "bar-value"}:
                size = 10 if layout == "tech-bars" else 11
            else:
                size = 12
            scale = size / 100
            font = fonts[kind in ("metric-unit", "bar-value") or attrs.get("font-weight") == "650"]
            x, y = float(attrs["x"]), float(attrs["y"])
            advance = float(attrs.get("textLength", font.getlength(text) * scale))
            left = -advance * {"start": 0, "middle": .5, "end": 1}[attrs.get("text-anchor", "start")]
            right = left + advance
            _, ascent, _, descent = font.getbbox(text, anchor="ls")
            top, bottom = ascent * scale, descent * scale
            if kind == "axis-title":
                if attrs["data-axis"] == "left":
                    left, right, top, bottom = top, bottom, -right, -left
                else:
                    left, right, top, bottom = -bottom, -top, left, right
            left, right, top, bottom = x + left, x + right, y + top, y + bottom
            assert 0 <= left < right <= width and 0 <= top < bottom <= height, (layout, text)
            if bottom > 29:
                assert all(d <= left or d >= right for d in dividers), (layout, text)
            for other, l, r, t, b in bounds:
                assert right <= l or left >= r or bottom <= t or top >= b, (layout, text, other)
            bounds.append((text, left, right, top, bottom))


def test_public_destination_guards_and_rebuild(tmp_path):
    from urban_energy.study.public_portal import destination

    study, stock = tmp_path / "study", tmp_path / "stock"
    for path in [study, study / "portal", study / "dashboard", study / "scenario_2pct_wfh",
                 study / "scenarios" / "example", stock]:
        with pytest.raises(ValueError, match="protected"), destination(path, study, stock):
            pytest.fail("entered protected destination")
    output = study / "portal_public"
    with destination(output, study, stock) as site:
        (site / "data").mkdir(parents=True)
        (site / "data/core.json").write_text('{"release":"public"}')
        (site / "stale").symlink_to(study)
    with pytest.raises(RuntimeError), destination(output, study, stock):
        raise RuntimeError("interrupted")
    assert (output / "stale").is_symlink()
    with destination(output, study, stock) as site:
        site.mkdir()
        (site / "index.html").write_text("new")
    assert list(output.iterdir()) == [output / "index.html"]
    assert (output / "index.html").read_text() == "new"
