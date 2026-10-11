"""Profile schema, validation and trait-derivation tests."""
from __future__ import annotations

import pytest

from urban_energy.behavior.survey_feedback.profiles import (
    PredictedHouseholdProfile,
    RawSurveyProfile,
    ResidentTraits,
    canon_category,
    derive_propensities,
    derive_traits,
    validate_distribution,
)
from urban_energy.behavior.survey_feedback.rng import RngRegistry
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
    legacy_participation_prob,
    time_window_for_local_hour,
)


@pytest.fixture()
def params() -> SurveyFeedbackV0Params:
    return SurveyFeedbackV0Params()


@pytest.fixture()
def rng() -> RngRegistry:
    return RngRegistry(base_seed=7, replicate_id="r001")


class TestCanonCategory:
    def test_frequency_tokens(self) -> None:
        assert canon_category("Always") == "always"
        assert canon_category(" Sometime ") == "sometime"
        assert canon_category("Non likely") == "non_likely"

    def test_temperature_range_classes(self) -> None:
        assert canon_category("0°C") == "0"
        assert canon_category("1-2°C") == "1_2"
        assert canon_category("3 to 4°C") == "3_4"
        assert canon_category(">4°C") == "gt_4"
        assert canon_category("3+°C") == "3plus"

    def test_unknown_markers(self) -> None:
        for v in (None, "", "unknown", "Prefer not to say", "n/a", "-"):
            assert canon_category(v) is None


class TestValidateDistribution:
    def test_missing_uses_prior_with_flag(self) -> None:
        flags: list[str] = []
        d = validate_distribution(None, {"a": 1.0}, "x", flags)
        assert d == {"a": 1.0}
        assert "x:prior_applied" in flags

    def test_renormalization_flagged(self) -> None:
        flags: list[str] = []
        d = validate_distribution({"a": 2.0, "b": 2.0}, {"a": 1.0}, "x", flags)
        assert d == {"a": 0.5, "b": 0.5}
        assert "x:probabilities_renormalized" in flags

    def test_negative_rejected(self) -> None:
        with pytest.raises(ValueError):
            validate_distribution({"a": -0.5, "b": 1.5}, {"a": 1.0}, "x", [])

    def test_all_zero_uses_prior(self) -> None:
        flags: list[str] = []
        d = validate_distribution({"a": 0.0}, {"a": 1.0}, "x", flags)
        assert d == {"a": 1.0}
        assert "x:prior_applied" in flags


class TestTimeWindows:
    def test_windows(self) -> None:
        assert time_window_for_local_hour(6) == "morning"
        assert time_window_for_local_hour(10) == "morning"
        assert time_window_for_local_hour(11) == "afternoon"
        assert time_window_for_local_hour(16) == "evening"
        assert time_window_for_local_hour(19) == "evening"
        assert time_window_for_local_hour(20) == "night"
        assert time_window_for_local_hour(3) == "night"


class TestRawProfileTraits:
    def test_full_raw_profile(self, params, rng) -> None:
        p = RawSurveyProfile(
            person_id="p1", household_id="h1",
            comfort_winter="Comfortable",
            heating_system_set_point="Always",
            temperature_range_set_point_change="3-4°C",
            willingness_change_set_point_evening="Mostly",
            willingness_DR="Very likely",
            heating_system_set_point_control="HEMS control",
            heating_habit_flags=["heat off when away", "heat off when away"],
            T_pref_C=21.0, comfort_low_C=20.0, comfort_high_C=23.0,
        )
        t = derive_traits(p, params, rng)
        # shared record holds categories/facts; numerics are policy-private
        assert t.adjust_category == "always"
        prop = derive_propensities(t, params)
        assert prop.adjust_propensity == params.adjust_frequency_map["always"]
        assert t.dr_delta_class == "3_4"
        assert prop.dr_delta_interval_K == (3.0, 4.0)
        assert t.period_classes["evening"] == "mostly"
        assert prop.period_propensities["evening"] == \
            params.period_willingness_map["mostly"]
        assert t.T_pref_C == 21.0 and t.comfort_low_C == 20.0
        # comfort label kept as evidence, never converted to degrees
        assert t.comfort_winter_label == "Comfortable"
        assert t.trait_source["comfort_label"] == "survey_evidence_only"
        # delegation recorded but grants nothing
        assert t.delegation is not None
        assert "delegation" in t.trait_source
        # habit flags deduplicated + canonicalized
        assert t.heating_habit_flags == ["heat_off_when_away"]

    def test_unknown_answers_use_declared_prior_not_refusal(
        self, params, rng
    ) -> None:
        p = RawSurveyProfile(person_id="p2", household_id="h2")  # all answers None
        t = derive_traits(p, params, rng)
        assert any("prior_applied" in f for f in t.quality_flags)
        # an actual category was drawn from the declared prior, not "refuse"
        assert t.dr_willingness_category in \
            params.profile.priors.prior_dr_willingness
        assert t.dr_delta_class in params.dr_delta_intervals_K
        assert t.trait_source["dr_willingness"].startswith("prior")

    def test_comfort_label_scenario_changes_speed_not_temperature(
        self, rng
    ) -> None:
        p = RawSurveyProfile(
            person_id="p3", household_id="h3",
            comfort_winter="Very uncomfortable",
            T_pref_C=20.0, comfort_low_C=19.0, comfort_high_C=22.0,
        )
        off_p = SurveyFeedbackV0Params()
        on_p = SurveyFeedbackV0Params(
            comfort_label_scenario="comfort_label_response_v1")
        off = derive_traits(p, off_p, rng)
        on = derive_traits(p, on_p, RngRegistry(base_seed=7, replicate_id="r001"))
        # the label modulates the POLICY-PRIVATE hazard multiplier only; the
        # shared trait record keeps it as evidence in both configs
        assert off == on  # shared record identical: label is facts, not speed
        assert derive_propensities(off, off_p).label_lambda_multiplier == 1.0
        assert derive_propensities(
            on, on_p).label_lambda_multiplier == pytest.approx(1.5)
        # band unchanged in both cases — labels never become temperatures
        assert on.comfort_low_C == off.comfort_low_C == 19.0
        assert on.comfort_high_C == off.comfort_high_C == 22.0


class TestPredictedProfileTraits:
    def test_predicted_probabilities_sampled_once(self, params, rng) -> None:
        p = PredictedHouseholdProfile(
            household_id="h9", person_id="p9",
            heating_dr_willingness={"always": 0.0, "sometimes": 1.0,
                                  "rarely_never": 0.0},
            set_point_willingness={
                "evening": {"mostly": 1.0},
            },
            temperature_set_point_change={"0": 0.0, "1_2": 1.0, "3plus": 0.0},
        )
        t = derive_traits(p, params, rng)
        assert t.dr_willingness_category == "sometimes"
        assert t.dr_delta_class == "1_2"
        assert t.period_classes["evening"] == "mostly"
        # missing windows fell back to prior with flags
        assert any("set_point_willingness_morning:prior_applied" in f
                   for f in t.quality_flags)
        assert t.trait_source["dr_willingness"].startswith("prediction")

    def test_predicted_deterministic_per_seed(self, params) -> None:
        p = PredictedHouseholdProfile(
            household_id="h9", person_id="p9",
            heating_dr_willingness={"always": 0.3, "sometimes": 0.3,
                                  "rarely_never": 0.4},
        )
        a = derive_traits(p, params, RngRegistry(11, "r0"))
        b = derive_traits(p, params, RngRegistry(11, "r0"))
        assert a.dr_willingness_category == b.dr_willingness_category
        c = derive_traits(p, params, RngRegistry(11, "r1"))
        # replicate changes the stream (may coincidentally match category,
        # but must not crash and must be a valid category)
        assert c.dr_willingness_category in params.dr_acceptance_map or \
            c.dr_willingness_category in \
            params.profile.priors.prior_dr_willingness

    def test_renormalized_predicted_probabilities_flagged(self, params, rng) -> None:
        p = PredictedHouseholdProfile(
            household_id="h9", person_id="p9",
            heating_dr_willingness={"always": 2.0, "sometimes": 2.0},
        )
        t = derive_traits(p, params, rng)
        assert any("heating_dr_willingness:probabilities_renormalized" in f
                   for f in t.quality_flags)

    def test_bad_window_name_rejected(self) -> None:
        with pytest.raises(Exception):
            PredictedHouseholdProfile(
                household_id="h9",
                set_point_willingness={"teatime": {"mostly": 1.0}},
            )


class TestLegacyMapping:
    def test_legacy_mapping_is_comparison_only(self) -> None:
        assert legacy_participation_prob("Always") == 1.0
        assert legacy_participation_prob("Sometimes") == 0.5
        assert legacy_participation_prob("Rarely") == 0.0
        assert legacy_participation_prob(None) == 0.0
