"""Synthetic records using observed option vocabulary, without personal data."""
import copy
import csv
import json

import pytest

from urban_energy.behavior.survey_feedback.profiles import derive_traits
from urban_energy.behavior.survey_feedback.rng import RngRegistry
from urban_energy.contracts.scenario import ScenarioPerson
from urban_energy.parameters.behavior.survey_feedback import SurveyFeedbackV0Params
from urban_energy.study.normalization import (
    PROBABILITY_COLUMNS, RAW_MAPS, WINDOW_FIELDS, PreferencePrior,
    freeze_profile, normalize_habits, normalize_predicted, normalize_raw,
    strict_distribution, study_policy_parameters,
    verify_bound_crosswalk,
)
from urban_energy.behavior.adapters.crosswalk import build_crosswalk, write_crosswalk_csv
from urban_energy.behavior.adapters.trace import sha256_file


IDENTITY = {"household_id": "fixture_h1", "runtime_agent_id": "fixture_p1",
            "building_id": "fixture_b1"}


def raw_row():
    row = {field: "No answer" for field in RAW_MAPS}
    row.update(comfort_winter="Somewhat uncomfortable", comfort_summer="Very comfortable",
        heating_system_set_point="Always", temperature_range_set_point_change="1-2°C / 2-4°F",
        willingness_DR="Very likely- I would be happy to adjust my usage",
        Heating_control="Collective", heating_system_set_point_control="Complete control",
        heating_system_set_point_change_time="Few hours (eg 3-4 hours)",
        cooling_needs="I switch on heating only when at home; I set timers or smart controls to adjust heating")
    row.update({field: "Mostly" for field in WINDOW_FIELDS.values()})
    return row


def predicted_row():
    row = {"Heating_control": "Collective"}
    for name, columns in PROBABILITY_COLUMNS.items():
        selected = "rarely_never" if name != "temperature_set_point_change" else "1_2"
        for category, column in columns.items():
            row[column] = "1" if category == selected else "0"
        row[f"{name}_predicted_class"] = "Rarely/Never" if selected == "rarely_never" else "1-2 C / 2-4 F"
    return row


def test_real_raw_vocabulary_preserves_thermal_and_willingness_meaning():
    normalized = normalize_raw(raw_row(), IDENTITY)
    frozen = freeze_profile(normalized, "0")
    assert frozen.traits.dr_delta_class == "1_2"
    assert frozen.traits.dr_willingness_category == "very_likely"
    assert frozen.provenance["policy_traits"]["dr_accept_propensity"] == 0.85
    assert frozen.provenance["policy_traits"]["dr_delta_interval_K"] == [1.0, 2.0]
    assert frozen.traits.comfort_winter_label == "somewhat_uncomfortable"
    assert frozen.traits.comfort_summer_label == "very_comfortable"
    assert frozen.traits.T_pref_C == 20.0
    assert normalized.evidence["temperature_range_set_point_change"]["raw"] == "1-2°C / 2-4°F"
    assert frozen.traits.heating_habit_flags == ["heat_only_when_home", "timers_or_smart_controls"]


@pytest.mark.parametrize("answer", ["I dont know", "I don’t know", "Don't know", "No answer", ""])
def test_known_unknowns_use_declared_prior_with_flags(answer):
    row = raw_row()
    row["heating_system_set_point"] = answer
    normalized = normalize_raw(row, IDENTITY)
    frozen = freeze_profile(normalized, "0")
    assert normalized.profile.heating_system_set_point is None
    assert "heating_system_set_point:recognized_missing" in normalized.quality_flags
    assert "heating_system_set_point:prior_applied" in frozen.traits.quality_flags
    assert frozen.traits.trait_source["adjust_category"] == "prior"


def test_unseen_category_fails_instead_of_falling_back():
    row = raw_row()
    row["willingness_DR"] = "Maybe after a payment"
    with pytest.raises(ValueError, match="unrecognized category"):
        normalize_raw(row, IDENTITY)


def test_missing_raw_column_is_not_a_missing_answer():
    row = raw_row()
    del row["comfort_winter"]
    with pytest.raises(ValueError, match="missing fields"):
        normalize_raw(row, IDENTITY)


def test_habit_unknown_mixed_with_real_selection_fails():
    with pytest.raises(ValueError, match="mixed"):
        normalize_habits("I dont know; I do not use heating regularly")


@pytest.mark.parametrize("values", [
    {"a": -0.1, "b": 1.1}, {"a": -1e-12, "b": 1.0},
    {"a": "nan", "b": 1.0}, {"a": "inf", "b": 0.0},
    {"a": 0, "b": 0}, {"a": 0.2, "b": 0.2},
    {"a": "", "b": 1}, {"a": None, "b": 1}, {"a": 1},
    {"a": 1, "b": 0, "new_class": 0},
])
def test_illegal_probabilities_fail(values):
    with pytest.raises(ValueError):
        strict_distribution(values, {"a", "b"}, "fixture")


def test_only_float_roundoff_is_renormalized_and_flagged():
    flags = []
    result = strict_distribution({"a": 0.50000001, "b": 0.5}, {"a", "b"}, "fixture", flags)
    assert sum(result.values()) == pytest.approx(1)
    assert flags == ["fixture:roundoff_normalized"]


def test_coarsened_prediction_category_has_explicit_mapping():
    normalized = normalize_predicted(predicted_row(), IDENTITY)
    frozen = freeze_profile(normalized, "0")
    assert frozen.traits.period_classes == {w: "rarely_never" for w in WINDOW_FIELDS}
    assert frozen.provenance["policy_traits"]["period_propensities"] == {w: 0.1 for w in WINDOW_FIELDS}
    assert frozen.traits.trait_source["adjust_category"] == "prior"
    assert frozen.traits.comfort_winter_label is None


def test_unknown_prediction_column_and_unknown_class_fail():
    row = predicted_row()
    row["heating_dr_willingness_prob_surprise"] = "0"
    with pytest.raises(ValueError, match="columns differ"):
        normalize_predicted(row, IDENTITY)
    row = predicted_row()
    row["heating_dr_willingness_predicted_class"] = "Surprise"
    with pytest.raises(ValueError, match="unrecognized category"):
        normalize_predicted(row, IDENTITY)


def test_argmax_disagreement_is_retained_but_sampling_uses_probability():
    row = predicted_row()
    row["heating_dr_willingness_predicted_class"] = "Always"
    normalized = normalize_predicted(row, IDENTITY)
    assert "heating_dr_willingness_predicted_class:differs_from_probability_argmax" in normalized.quality_flags
    assert freeze_profile(normalized, "0").traits.dr_willingness_category == "rarely_never"


def test_frozen_profile_and_comfort_evaluation_share_identical_reference():
    normalized = normalize_predicted(predicted_row(), IDENTITY)
    prior = PreferencePrior(distribution="uniform", mean_C=20, half_range_K=1)
    frozen = freeze_profile(normalized, "fixture_replicate", preference=prior)
    person = ScenarioPerson.model_validate(frozen.scenario_person)
    for key in ("T_pref_C", "comfort_low_C", "comfort_high_C"):
        assert getattr(person, key) == frozen.policy_profile[key]
    # A subsequent policy reset consumes the resident_traits object without
    # resampling, even with a different event/hazard registry seed.
    consumed = derive_traits(frozen.policy_profile, SurveyFeedbackV0Params(), RngRegistry(999, "different"))
    assert consumed.model_dump() == frozen.traits.model_dump()
    again = freeze_profile(normalized, "fixture_replicate", preference=prior)
    assert again.to_dict() == frozen.to_dict()
    other = freeze_profile(normalized, "different_replicate", preference=prior)
    assert other.traits.T_pref_C != frozen.traits.T_pref_C
    assert 19 <= frozen.traits.T_pref_C <= 21
    json.dumps(frozen.to_dict())


def test_order_independent_trait_sampling_and_separate_preference_stream():
    normalized = normalize_predicted(predicted_row(), IDENTITY)
    default = freeze_profile(normalized, "0")
    random_pref = freeze_profile(normalized, "0", preference=PreferencePrior(distribution="uniform", half_range_K=1))
    for key in ("adjust_category", "dr_willingness_category", "dr_delta_class", "period_classes"):
        assert getattr(default.traits, key) == getattr(random_pref.traits, key)
    other = normalize_predicted(predicted_row(), {**IDENTITY, "runtime_agent_id": "fixture_p2"})
    first = freeze_profile(other, "0")
    freeze_profile(normalized, "different")
    assert freeze_profile(other, "0").to_dict() == first.to_dict()


def test_missing_numeric_mapping_cannot_silently_use_fallback():
    normalized = normalize_predicted(predicted_row(), IDENTITY)
    params = study_policy_parameters()
    del params["period_willingness_map"]["rarely_never"]
    with pytest.raises(ValueError, match="lacks explicit policy mapping"):
        freeze_profile(normalized, "0", parameters=params)


def test_invalid_custom_prior_fails_before_sampling():
    normalized = normalize_predicted(predicted_row(), IDENTITY)
    params = copy.deepcopy(study_policy_parameters())
    params["profile"]["priors"]["prior_adjust_frequency"] = {"always": 0.0}
    with pytest.raises(ValueError, match="probability sum"):
        freeze_profile(normalized, "0", parameters=params)


@pytest.mark.parametrize("kwargs", [{"mean_C": float("nan")}, {"distribution": "normal"},
    {"half_range_K": -1}, {"low_offset_K": 0}, {"half_range_K": 1}])
def test_invalid_preference_prior_fails(kwargs):
    with pytest.raises(ValueError):
        PreferencePrior(**kwargs)


@pytest.fixture
def bound_sources(tmp_path):
    def write_csv(path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(records[0]))
            writer.writeheader()
            writer.writerows(records)
    paths = {"survey": tmp_path / "raw/households/data_survey_for_llm.csv",
        "household": tmp_path / "raw/households/hvac_flexibility_household_dataset.csv",
        "qb": tmp_path / "raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv",
        "agents": tmp_path / "raw/personas/agentsV3.json",
        "trace48h": tmp_path / "raw/traces/result48h.csv"}
    # Sparse survey IDs deliberately disprove id-minus-one arithmetic.
    common = {"gender": "Woman", "age": "30", "Total_number_members": "2", "postal_code": "0000"}
    survey = [{"id": str(i * 2 + 1), **common} for i in range(16)]
    household = [{"household_id": str(i), **common} for i in range(16)]
    qb = [{"household_id": str(i), "qb_egid": f"fixture_b{i}"} for i in range(16)]
    write_csv(paths["survey"], survey)
    write_csv(paths["household"], household)
    write_csv(paths["qb"], qb)
    paths["agents"].parent.mkdir(parents=True)
    paths["agents"].write_text(json.dumps([{"id": r["id"]} for r in survey]))
    write_csv(paths["trace48h"], [{"id": "fixture_trace", "value": "0"}])
    crosswalk = build_crosswalk(paths["survey"], paths["agents"], paths["household"], paths["qb"])
    write_crosswalk_csv(crosswalk, tmp_path / "derived/entity_crosswalk.csv")
    (tmp_path / "derived/entity_crosswalk_verify.json").write_text(json.dumps({
        "ok": True, "failures": [], "source_hashes": {n: sha256_file(p) for n, p in paths.items()}}))
    return tmp_path, paths


def test_crosswalk_is_reused_with_attribute_verified_sparse_ids(bound_sources):
    root, _ = bound_sources
    rows, report = verify_bound_crosswalk(root)
    assert report["ok"] and report["verified_rows"] == 16
    assert len(report["source_hashes"]) == 5
    assert rows[11]["survey_id"] == "23"
    assert rows[11]["household_id"] == "11"
    assert report["arithmetic_disproof_count"] == 6


@pytest.mark.parametrize("source", ["survey", "household", "qb", "agents", "trace48h"])
def test_changed_bound_source_fails_before_using_crosswalk(bound_sources, source):
    root, paths = bound_sources
    with paths[source].open("a") as handle:
        handle.write("\n")
    with pytest.raises(ValueError, match="bound sources changed"):
        verify_bound_crosswalk(root)


def test_duplicate_identity_in_crosswalk_fails(bound_sources):
    root, _ = bound_sources
    path = root / "derived/entity_crosswalk.csv"
    path.write_text(path.read_text().replace("hh_0001", "hh_0000"))
    with pytest.raises(ValueError, match="duplicate"):
        verify_bound_crosswalk(root)


def test_wrong_building_reference_in_crosswalk_fails(bound_sources):
    root, _ = bound_sources
    path = root / "derived/entity_crosswalk.csv"
    path.write_text(path.read_text().replace("fixture_b0,", "fixture_wrong,"))
    with pytest.raises(ValueError, match="building reference"):
        verify_bound_crosswalk(root)
