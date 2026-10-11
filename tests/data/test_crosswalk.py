"""D01/D02: crosswalk binds hash, verifies past row 10, never uses id-1."""
from __future__ import annotations

import json

import pytest

from urban_energy.behavior.adapters.crosswalk import (
    build_crosswalk,
    check_canonical_ids,
    match_trace_ids_to_personas,
    verify_crosswalk,
)
from urban_energy.behavior.adapters.trace import sha256_file


@pytest.fixture(scope="module")
def paths(synth):
    return {
        "survey": synth / "households" / "synth_survey.csv",
        "agents": synth / "personas" / "synth_agents.json",
        "hh": synth / "households" / "synth_household_dataset.csv",
        "trace": synth / "traces" / "synth_trace_result48.csv",
    }


def _load_csv(p):
    import csv
    return list(csv.DictReader(open(p, newline="", encoding="utf-8")))


def test_build_and_verify_post_row10(paths) -> None:
    survey_rows = _load_csv(paths["survey"])
    hh_rows = _load_csv(paths["hh"])
    rows = build_crosswalk(paths["survey"], paths["agents"], paths["hh"])
    assert len(rows) == 16
    rep = verify_crosswalk(rows, survey_rows, hh_rows)
    assert rep["ok"], rep["failures"]
    assert rep["post_row10_samples_checked"] >= 5
    # arithmetic id-1 only coincides for the first 10 rows
    assert all(r.arithmetic_consistent for r in rows[:10])
    assert not any(r.arithmetic_consistent for r in rows[10:])
    assert rep["arithmetic_disproof_count"] == 6


def test_crosswalk_binds_source_hash(paths) -> None:
    rows = build_crosswalk(paths["survey"], paths["agents"], paths["hh"])
    assert all(r.source_hash == sha256_file(paths["survey"]) for r in rows)


def test_arithmetic_mapping_is_detected_as_wrong(paths) -> None:
    """Joining household by survey_id-1 must fail verification for rows>10."""
    survey_rows = _load_csv(paths["survey"])
    hh_rows = _load_csv(paths["hh"])
    rows = build_crosswalk(paths["survey"], paths["agents"], paths["hh"])
    # corrupt the table the way an arithmetic join would
    for r in rows:
        if r.arithmetic_id_minus_1:
            r.household_id = r.arithmetic_id_minus_1
    rep = verify_crosswalk(rows, survey_rows, hh_rows)
    assert not rep["ok"]
    # row 10 (survey_id 12 -> arithmetic household 11) is a detected error
    assert any(f.startswith("row 1") for f in rep["failures"])


def test_trace_id_to_persona_attribute_match(paths) -> None:
    personas = json.load(open(paths["agents"]))
    m = match_trace_ids_to_personas(paths["trace"], personas)
    # fixture profile (Female, 30, High school) uniquely matches persona id 1
    assert m["s1"]["status"] == "verified"
    assert m["s1"]["persona_id"] == "1"


def test_ambiguous_profile_not_verified(paths, tmp_path) -> None:
    personas = json.load(open(paths["agents"]))
    # a profile that matches every Female persona -> ambiguous, not guessed
    for p in personas:
        p["age"] = 30  # make them indistinguishable
    m = match_trace_ids_to_personas(paths["trace"], personas)
    assert m["s1"]["status"] == "ambiguous"


def test_d02_canonical_ids_checked_not_transformed(paths) -> None:
    rep = check_canonical_ids(["u1", "u2", "u3"], {"u1", "u2", "u3", "u4"})
    assert rep["ok"]
    rep = check_canonical_ids(["u1", "u1", "u9"], {"u1", "u2"})
    assert not rep["ok"]
    assert rep["duplicates"] == ["u1"]
    assert rep["unresolved_references"] == ["u9"]
