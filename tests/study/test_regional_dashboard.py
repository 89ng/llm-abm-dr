from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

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
                "weeks": {"winter": {"initial_t_air_C": 20.0, "initial_t_mass_C": 20.0, "arms": {}}},
            }
        },
        "inspector_buildings_supplemental": {},
    }
    src = tmp_path / "dashboard_data.json"
    src.write_text(json.dumps(sample_bundle), encoding="utf-8")
    out = tmp_path / "dashboard"

    stats = dash.build_dashboard(src, out)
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

    insp = json.loads((out / "data" / "inspectors" / "EG1.json").read_text(encoding="utf-8"))
    assert insp["egid"] == "EG1"
    assert insp["tier"] == "primary"
    assert insp["meta"]["era"] == ">2010"


def test_dashboard_js_syntax_valid_if_node_available():
    js_path = dash.ASSETS_DIR / "app.js"
    assert js_path.exists()
    node = shutil.which("node")
    if node:
        proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
