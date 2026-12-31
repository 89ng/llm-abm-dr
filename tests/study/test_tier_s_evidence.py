"""Exercise the verified ID namespaces, biography gates and matched postal cohort."""

import csv
import json
from collections import Counter
from pathlib import Path

import pytest

from urban_energy.behavior.llm.persona import PersonaConfig, load_personas
from urban_energy.behavior.llm.persona_v4 import (
    BiographySlots,
    PersonaEvidenceV1,
    classify_field,
    load_persona_evidence,
    validate_biography_v4,
)
from urban_energy.study.tier_s_cohort import (
    ANCHORS,
    AUDIT,
    STRATA,
    clean_stratum,
    generate_manifest,
    select_tier_s,
)

ROOT = Path(__file__).resolve().parents[2]

# Ordinary prose is shared here to isolate the structural assertions in each test.
LIFE = """Much of the day falls into a familiar rhythm. In the morning there is time to get dressed and
think about what needs doing around the house. Some tasks are short enough to fit between meals.
Others need a longer stretch of time. A quiet evening at home leaves room for everyday things like
putting the kitchen back in order or finding something to watch. The timing of dinner helps shape
the rest of the evening. The final part of the day is usually a chance to slow down before bed.

The weekend has its own rhythm, with time to make meals and take care of things around the home.
There is often a choice between doing a small chore now and leaving it for another part of the day.
After a meal, clearing the table and putting things away make it easier to get started the next time.
The warmth of the rooms matters most when spending time at home in winter. Small changes in plans
are easy to fit around these routines, especially when the rest of the evening is free. """
CLAUSES = {
    "hh_0233": "She is a homeowner with individual heating. She uses her own washing machine and a dishwasher but has no dryer. She has no smart-home hub.",
    "hh_0547": "He is a tenant. Heating is centrally managed. He uses a shared laundry room with a fixed slot. There is no dishwasher or private washing machine.",
    "hh_0005": "He is a homeowner with individual heating. He has a private washing machine, no dishwasher and no dryer. He lives alone.",
    "hh_0181": "She is a tenant with collective heating. She uses the shared laundry room during a fixed slot and has a dishwasher in the kitchen.",
}


@pytest.fixture(scope="module")
def profiles():
    return load_persona_evidence(ROOT / "data/local")


@pytest.fixture(scope="module")
def audit():
    return json.loads((ROOT / AUDIT).read_text())


def test_survey_and_crosswalk(profiles):
    assert len(profiles) == 985
    assert Counter(p.heating_control for p in profiles.values()) == {
        "Individual": 356,
        "Collective": 593,
        None: 36,
    }
    for runtime, expected in zip(ANCHORS, ["251", "576", "6", "195"]):
        p = profiles[runtime]
        assert p.survey_id == p.persona_id == expected
        assert p.runtime_agent_id == runtime and int(runtime[3:]) == int(p.household_id)
        assert not {"Home", "Address", "name"} & p.evidence.keys()
        assert p.compiler_row()["household_id"] == p.household_id
        assert len(p.source_sha256) == len(p.crosswalk_sha256) == 64
        assert validate_biography_v4(LIFE + CLAUSES[runtime], p) == []
    assert profiles["hh_0547"].laundry == profiles["hh_0181"].laundry == "Shared-Fixed"
    assert profiles["hh_0233"].laundry == "Private"
    assert profiles["hh_0005"].has_member_65plus
    assert profiles["hh_0005"].field("washer_delay_time").status == "skipped"
    assert profiles["hh_0005"].observed("washer_delay_time") is None
    assert sum(p.heating_delegation is True for p in profiles.values()) == 204
    assert sum(p.heating_delegation and p.hems_present or False for p in profiles.values()) == 18
    many = [p for p in profiles.values() if p.observed("washer_count") == "More than 2"]
    assert len(many) == 9 and all(p.count_lower_bound("washer") == 3 for p in many)


def test_six_statuses_and_conflicts():
    assert all(
        classify_field("a", v).status == "unknown" for v in ("Don't know", "I don’t know", "I dont know")
    )
    assert [classify_field("a", v).status for v in ["Yes", "", "No answer", None]] == [
        "observed",
        "skipped",
        "refused",
        "missing",
    ]
    row = {
        "id": "49",
        "age": "56",
        "washer_dryer_shared": "No",
        "fixed_time_use_washer_dryer": "Yes",
        "Age_of_all_members": "80; 21",
        "Total_number_members": "2",
    }
    p = PersonaEvidenceV1.from_survey(
        row,
        {"runtime_agent_id": "hh_0001", "household_id": "1", "survey_id": "49", "persona_id": "49"},
        source_sha256="a" * 64,
        crosswalk_sha256="b" * 64,
    )
    assert p.field("fixed_time_use_washer_dryer").status == "conflicting"
    assert p.field("age").status == "conflicting"
    assert p.has_member_65plus and p.age_band is None
    assert p.field("dryer_count").status == "missing" and p.count_lower_bound("dryer") is None


@pytest.mark.parametrize(
    "phrase",
    [
        "DEMAND Response",
        "DR participant",
        "grid flexibility",
        "peak shaving",
        "load shifting",
        "grid operator",
        "willingness score",
        "survey respondent",
        "setpoint tolerance",
        "energy optimisation",
        "energy optimization",
        "HEMS",
        "kWh",
        "CHF",
        "HEATING_CONTROL",
        "fixed_time_use_washer_dryer",
        "washer_count",
        "hh_0233",
        "21°C",
    ],
)
def test_biography_focalism_and_identifiers(profiles, phrase):
    assert validate_biography_v4(LIFE + CLAUSES["hh_0233"] + " " + phrase, profiles["hh_0233"])


@pytest.mark.parametrize(
    "key,claim,error",
    [
        ("hh_0233", "She runs her dryer every morning.", "ownership:dryer"),
        ("hh_0233", "She uses the shared laundry room.", "laundry_access"),
        ("hh_0547", "He owns a dishwasher.", "ownership:dishwasher"),
        ("hh_0547", "He has a private washing machine.", "laundry_access"),
        ("hh_0547", "He is a homeowner.", "tenure"),
        ("hh_0005", "He has a smart-home controller.", "automation_hardware"),
        ("hh_0005", "He allows an automated system to adjust heating.", "heating_delegation"),
        ("hh_0005", "His heating is centrally controlled.", "heating_control"),
        ("hh_0181", "She is free to do laundry whenever she wants.", "laundry_booking"),
        ("hh_0181", "She has individual heating.", "heating_control"),
    ],
)
def test_biography_factual_rejections(profiles, key, claim, error):
    assert error in validate_biography_v4(LIFE + CLAUSES[key] + " " + claim, profiles[key])


def test_agents_v4_validates_all_tier_s_residents(profiles, audit):
    path = ROOT / "outputs/wave2a/tier_s/agentsV4_tier_s_64.json"
    library = load_personas(PersonaConfig(path=str(path)))
    rows = select_tier_s(profiles, audit)["rows"]
    assert len(json.loads(path.read_text())) == len(library.texts) == 64
    assert set(library.texts) == {row["runtime_agent_id"] for row in rows}
    failures = {
        pid: errors
        for pid, text in library.texts.items()
        if (errors := validate_biography_v4(text, profiles[pid]))
    }
    assert not failures


@pytest.mark.parametrize(
    "phrase",
    [
        "She uses her own washer.",
        "Washing is done in the apartment’s own machine.",
    ],
)
def test_shared_access_and_private_washer_are_independent(profiles, phrase):
    assert validate_biography_v4(LIFE + phrase, profiles["hh_0082"]) == []
    assert "laundry_access" in validate_biography_v4(LIFE + phrase, profiles["hh_0547"])


def test_laundry_clause_boundaries_and_hardware_uncertainty(profiles):
    for prose in (
        "They wash without relying on the building's shared laundry room or a fixed booking slot.",
        "They follow household habits rather than fixed building bookings.",
        "Laundry is done at home rather than in a shared laundry room.",
        "Evenings are reserved for television and computer time before bed.",
    ):
        assert validate_biography_v4(LIFE + prose, profiles["hh_0233"]) == []
    assert "laundry_booking" in validate_biography_v4(
        LIFE + "They rely on a fixed building booking slot.", profiles["hh_0233"]
    )
    p = profiles["hh_0116"]
    assert p.hems_present is None
    assert validate_biography_v4(LIFE + "Smart-home controller ownership is unspecified.", p) == []
    for claim in ("He has a smart-home controller.", "He lacks a smart-home controller."):
        assert "automation_hardware" in validate_biography_v4(LIFE + claim, p)


def test_plain_english_versus_survey_headers(profiles):
    p = profiles["hh_0604"]
    assert validate_biography_v4(LIFE + "Time at home: a book and tea.", p) == []
    for header in ("Home: apartment", "Address = private", '"age": 35', "washer_count"):
        assert "raw_column" in validate_biography_v4(LIFE + header, p)


def test_label_swap_is_byte_exact(profiles):
    slots = BiographySlots("A {tenure} aged {age_band}. " + LIFE)
    before = slots.render(tenure="Tenant", age_band="65–74")
    after = slots.render(tenure="Homeowner", age_band="45–54")
    slots.assert_match(before, tenure="Tenant", age_band="65–74")
    slots.assert_match(after, tenure="Homeowner", age_band="45–54")
    with pytest.raises(ValueError, match="outside"):
        slots.assert_match(after.replace("weekend", "week-end"), tenure="Homeowner", age_band="45–54")
    assert "word_count" in validate_biography_v4("Too short", profiles["hh_0005"])
    assert "word_count" in validate_biography_v4(LIFE * 2, profiles["hh_0005"])


def test_deterministic_tier_s(profiles, audit, tmp_path):
    selected = select_tier_s(profiles, audit)
    rows = selected["rows"]
    assert len({r["household_id"] for r in rows}) == 64
    assert set(ANCHORS) <= {r["runtime_agent_id"] for r in rows if r["split"] == "dev_16"}
    records = {r["household_id"]: r for r in audit["records"]}
    for row in rows:
        r = records[row["household_id"]]
        assert r["included"] and r["resolved_status"] == "resolved"
        assert (r["resolved_technology"] == "heat_pump") == (row["heat_pumps_has"] == "Yes")
        p = profiles[row["runtime_agent_id"]]
        assert clean_stratum(p, dict(r, resolved_status="conflict")) is None
        assert (
            clean_stratum(
                p,
                dict(
                    r,
                    resolved_technology=(
                        "fuel_boiler" if r["resolved_technology"] == "heat_pump" else "heat_pump"
                    ),
                ),
            )
            is None
        )
    for stratum in STRATA:
        members = [r for r in rows if r["stratum"] == stratum]
        assert Counter(r["split"] for r in members) == {"dev_16": 4, "val_48": 12}
        assert {r["schedule_type"] for r in members} == {"away", "home", "partial", "flexible"}
        assert {r["laundry"] for r in members} == {"Private", "Shared-Fixed", "Shared-Flex"}
        for attr in ("tenure", "has_member_65plus"):
            counts = Counter(r[attr] for r in members)
            assert len(counts) == 2 and min(counts.values()) >= 6
    manifest = generate_manifest(tmp_path, data_root=ROOT / "data/local", audit_path=ROOT / AUDIT)
    assert (
        manifest["rows"] == rows == select_tier_s(dict(reversed(list(profiles.items()))), audit)["rows"]
    )
    assert json.loads((tmp_path / "tier_s.json").read_text()) == manifest
    with (tmp_path / "tier_s.csv").open() as f:
        assert [r["runtime_agent_id"] for r in csv.DictReader(f)] == [
            r["runtime_agent_id"] for r in rows
        ]
