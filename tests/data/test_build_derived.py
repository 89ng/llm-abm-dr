"""The derived-fixture builder works on synthetic inputs too (CI-safe)."""
from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import pytest

from urban_energy.behavior.adapters.build_derived import (
    build_derived_fixture,
    build_crosswalk_artifacts,
)


@pytest.fixture()
def fake_raw(synth, tmp_path) -> Path:
    """A raw-dir-shaped tree populated with synthetic fixtures."""
    raw = tmp_path / "raw"
    (raw / "households").mkdir(parents=True)
    (raw / "personas").mkdir()
    (raw / "traces").mkdir()
    shutil.copy(synth / "households" / "synth_survey.csv",
                raw / "households" / "data_survey_for_llm.csv")
    shutil.copy(synth / "households" / "synth_household_dataset.csv",
                raw / "households" /
                "hvac_flexibility_household_dataset.csv")
    shutil.copy(synth / "households" / "synth_household_dataset.csv",
                raw / "households" /
                "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv")
    shutil.copy(synth / "households" / "synth_hvac15min.csv",
                raw / "households" / "hvac_flexibility_15min_dataset.csv")
    shutil.copy(synth / "personas" / "synth_agents.json",
                raw / "personas" / "agentsV3.json")
    shutil.copy(synth / "traces" / "synth_trace_result48.csv",
                raw / "traces" / "result48h.csv")
    return raw


def test_build_crosswalk_artifacts(fake_raw, tmp_path) -> None:
    out = tmp_path / "derived"
    rep = build_crosswalk_artifacts(fake_raw, out)
    assert rep["ok"]
    assert (out / "entity_crosswalk.csv").exists()
    assert rep["post_row10_samples_checked"] == 6


def test_build_derived_fixture_anonymized(fake_raw, tmp_path) -> None:
    out = tmp_path / "derived_fixture"
    man = build_derived_fixture(fake_raw, out)
    assert (out / "manifest.json").exists()
    hh = list(csv.DictReader(open(out / "derived_households.csv")))
    # substitute ids only -- source ids never leak
    assert all(r["fx_household_id"].startswith("fx_h") for r in hh)
    assert not any("Address" in r or "lat" in r for r in hh)
    cw = list(csv.DictReader(open(out / "derived_crosswalk.csv")))
    bad = [r for r in cw if "INJECTED_ERROR" in r["mapping_method"]]
    assert len(bad) == 1  # the intentional arithmetic-error exposure row
    # load subset only contains picked households with fx ids
    m15 = list(csv.DictReader(open(out / "derived_hvac15min.csv")))
    assert all(r["household_id"].startswith("fx_h") for r in m15)
    assert len(m15) % 96 == 0
