from __future__ import annotations

import csv
import hashlib
import json
import shutil
import subprocess
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

import pytest

from urban_energy.study import regional_dashboard as dash
from urban_energy.study.regional_480 import ARMS, PRIORS, STEPS_DAY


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


def test_build_dashboard_splits_core_and_inspectors(tmp_path, method_sources):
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


def test_dashboard_js_syntax_valid_if_node_available():
    js_path = dash.ASSETS_DIR / "app.js"
    assert js_path.exists()
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_bilingual_dashboard_assets():
    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, dict(attrs)))

    assets = Assets()
    assets.feed((dash.ASSETS_DIR / "index.html").read_text(encoding="utf-8"))
    tabs = [attrs for _, attrs in assets.tags if attrs.get("role") == "tab"]
    assert [(attrs["data-layer"], attrs["data-i18n"]) for attrs in tabs] == [
        ("overview", "01 Overview"), ("spatial", "02 Spatial Map"),
        ("temporal", "03 Profiles & Equity"), ("inspector", "04 Building Inspector"),
        ("method-thermal", "M1 Thermal Physics"), ("method-nonhvac", "M2 Non-HVAC Simulator"),
        ("method-dr", "M3 Framework & DR"),
    ]
    assert [attrs["data-lang"] for _, attrs in assets.tags if "data-lang" in attrs] == ["zh", "en"]
    by_id = {attrs["id"]: attrs for _, attrs in assets.tags if "id" in attrs}
    assert by_id["flt-search"]["data-i18n-placeholder"] == "Search EGID / era…"
    assert by_id["thermal-canvas"]["data-i18n-aria"] == "Thermal parameter map"
    assert any(attrs.get("data-i18n-html") for _, attrs in assets.tags)
    assert all(not attrs.get(attr, "").startswith(("https:", "http:", "//"))
               for _, attrs in assets.tags for attr in ("src", "href"))
