"""Local-only checks against the restricted raw inputs.

These run only where ``data/local/raw`` is populated; they are skipped in CI
since raw data is never committed (D01 evidence on the real files).
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

RAW = Path(__file__).resolve().parents[2] / "data" / "local" / "raw"
pytestmark = pytest.mark.skipif(
    not (RAW / "traces" / "rand48.csv").exists(),
    reason="restricted raw inputs not present")


def test_raw_grid_and_origin(raw) -> None:
    snaps = [r for f in ("rand48.csv", "result48h.csv")
             for r in csv.DictReader(open(raw / "traces" / f))]
    assert min(int(r["day"]) * 86400 + int(r["t"]) for r in snaps) == 28801
    ids = {r["id"] for r in snaps}
    assert len(ids) == 10


def test_crosswalk_build_on_real_data(raw, tmp_path) -> None:
    from urban_energy.behavior.adapters.crosswalk import (
        build_crosswalk, match_trace_ids_to_personas, verify_crosswalk)
    survey = raw / "households" / "data_survey_for_llm.csv"
    hh = raw / "households" / "hvac_flexibility_household_dataset.csv"
    agents = raw / "personas" / "agentsV3.json"
    personas = json.load(open(agents))
    tm = match_trace_ids_to_personas(raw / "traces" / "result48h.csv",
                                     personas)
    assert all(m["status"] == "verified" for m in tm.values())
    rows = build_crosswalk(survey, agents, hh)
    srows = list(csv.DictReader(open(survey)))
    hrows = list(csv.DictReader(open(hh)))
    rep = verify_crosswalk(rows, srows, hrows)
    assert rep["ok"], rep["failures"][:5]
    assert rep["post_row10_samples_checked"] >= 900
    assert rep["arithmetic_disproof_count"] >= 900


def test_household_358_missing_and_669_load(raw) -> None:
    ids = set()
    miss669 = tot669 = 0
    with open(raw / "households" / "hvac_flexibility_15min_dataset.csv") as f:
        for r in csv.DictReader(f):
            hid = int(r["household_id"])
            ids.add(hid)
            if hid == 669:
                tot669 += 1
                if not r["total_kw"].strip():
                    miss669 += 1
    assert 358 not in ids and len(ids) == 984
    assert tot669 == 96 and miss669 == 60


def test_15min_source_on_real_data(raw) -> None:
    import asyncio
    from urban_energy.behavior.adapters import (
        Hvac15MinConfig, Hvac15MinSource)
    src = Hvac15MinSource(Hvac15MinConfig(
        path=raw / "households" / "hvac_flexibility_15min_dataset.csv",
        household_ids=["0", "669"]))
    src.reset({"run_id": "local"})
    f = asyncio.run(src.frame(0, 300))
    assert len(f.households) == 2
    h669 = next(h for h in f.households if h.household_id == "669")
    assert h669.occupancy_semantics.value == "household_presence_boolean"
