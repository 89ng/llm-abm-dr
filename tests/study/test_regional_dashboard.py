from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from urban_energy.study import regional_dashboard as dash


def test_build_dashboard_splits_core_and_inspectors(tmp_path):
    sample_bundle = {
        "meta": {"schema_version": 1, "scenario": "test", "population_buildings": 100},
        "annual_baseline": {"monthly": {}, "seasonal": {}, "total": {}},
        "weeks": {"winter": {"arms": {}}},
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

    stats = dash.build_dashboard(src, out, tmp_path / "missing.geojson")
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
