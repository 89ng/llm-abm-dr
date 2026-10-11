"""D06: bad data is classified, isolated/rejected/imputed -- never silent."""
from __future__ import annotations

import csv

import pytest

from urban_energy.behavior.adapters.data_quality import (
    audit_household_rows,
    total_kw_missing_shares,
)


def _load(p):
    return list(csv.DictReader(open(p, newline="", encoding="utf-8")))


@pytest.fixture(scope="module")
def report(synth):
    rows = _load(synth / "households" / "synth_household_dataset.csv")
    miss = total_kw_missing_shares(synth / "households" / "synth_hvac15min.csv")
    load_ids = {"0", "1", "2"}
    return audit_household_rows(rows, load_ids=load_ids, missing_total=miss)


def test_expected_issue_codes(report) -> None:
    by_hid = {h.household_id: h for h in report.households}
    assert "missing_thermal" in by_hid["3"].codes
    assert "zero_area" in by_hid["5"].codes
    assert "missing_floor_area" in by_hid["7"].codes
    assert "no_heat_source" in by_hid["9"].codes
    assert "type_sentinel" in by_hid["11"].codes
    assert "composite_source" in by_hid["12"].codes
    assert "shared_egid" in by_hid["13"].codes
    assert "shared_egid" in by_hid["14"].codes
    # hh2 has 8/96 missing total_kw cells
    assert "aggregate_missing" in by_hid["2"].codes
    # households 3..15 absent from the 15-min table -> missing_load
    assert "missing_load" in by_hid["4"].codes
    assert "missing_load" not in by_hid["0"].codes


def test_reject_and_impute_are_explicit(report) -> None:
    by_hid = {h.household_id: h for h in report.households}
    assert by_hid["3"].rejected  # missing_thermal -> reject
    z = next(i for i in by_hid["5"].issues if i.code == "zero_area")
    assert z.severity == "impute" and z.impute_source == "floor_area_m2"
    # shared egid is a flag, never an automatic coupling
    s = next(i for i in by_hid["13"].issues if i.code == "shared_egid")
    assert s.severity == "flag" and "no automatic" in s.detail
    # survey-vs-qb heat-source disagreement is flagged, not auto-resolved
    n = next(i for i in by_hid["9"].issues if i.code == "no_heat_source")
    assert "disagrees" in n.detail


def test_rejected_ids_list(report) -> None:
    assert report.rejected_ids() == ["3"]
    assert report.counts["missing_load"] == 13
