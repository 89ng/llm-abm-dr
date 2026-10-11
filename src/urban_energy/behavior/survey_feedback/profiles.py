"""Profile schemas and trait derivation for survey_feedback_v0.

Two input shapes are supported (docs/handoff/09):

* ``RawSurveyProfile`` — raw survey answers (categories, multi-select text).
* ``PredictedHouseholdProfile`` — categorical probability tables
  (heating_dr_willingness, set_point_willingness per window,
  temperature_set_point_change).

Both produce ``ResidentTraits``: persistent per-person traits drawn once per
(replicate, entity) on the dedicated ``traits`` RNG stream, before any event
propensity mapping is applied. Unknown/unanswered fields fall back to declared
priors with a quality flag — never to an implicit refusal.

M3's standardized schema is not yet delivered; these models are the adapter
surface. When M3 lands, add a thin ``from_m3_record`` converter here rather
than changing the policy.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic import Field, model_validator

from ...contracts.base import ContractModel
from ...parameters.behavior.survey_feedback import (
    TIME_WINDOW_NAMES,
    SurveyFeedbackV0Params,
)
from .rng import PURPOSE_TRAITS, RngRegistry

_PROB_SUM_TOL = 0.02  # allow small float drift before flagging renormalization
_NEG_TOL = 1e-9


def canon_category(value: Any) -> str | None:
    """Normalize a survey/predicted category token to a lowercase key.

    Examples: "Always"->"always", "Sometime"->"sometime", "Non likely"->
    "non_likely", "1 to 2°C"->"1_2", ">4°C"->"gt_4", "3+"->"3plus".
    Returns None for unknown / unanswered markers.
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("", "unknown", "n/a", "na", "none", "null", "prefer not to say",
             "don't know", "dont know", "no answer", "unanswered", "-", "--"):
        return None
    s = s.replace("°c", "").replace("°", "").strip()
    # temperature-range classes
    if re.fullmatch(r"0+(\.0+)?", s):
        return "0"
    m = re.fullmatch(r"(\d+)\s*(?:-|to|–)\s*(\d+)", s)
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    m = re.fullmatch(r"(?:>|more than|over|above)\s*(\d+)", s)
    if m:
        return f"gt_{m.group(1)}"
    m = re.fullmatch(r"(\d+)\s*(?:\+|plus)", s)
    if m:
        return f"{m.group(1)}plus"
    return re.sub(r"[\s\-]+", "_", s)


def validate_distribution(
    raw: dict[str, float] | None,
    prior: dict[str, float],
    name: str,
    flags: list[str],
) -> dict[str, float]:
    """Validate a categorical probability table.

    * missing/empty/all-zero -> declared prior, flag ``<name>:prior_applied``;
    * negative entries beyond float tolerance -> ValueError;
    * sums deviating from 1 are renormalized, flag
      ``<name>:probabilities_renormalized``.
    Keys are canonicalized with :func:`canon_category`.
    """
    if not raw:
        flags.append(f"{name}:prior_applied")
        return dict(prior)
    clean: dict[str, float] = {}
    for k, v in raw.items():
        key = canon_category(k) or str(k)
        try:
            f = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name}: non-numeric probability for {k!r}") from exc
        if f < -_NEG_TOL:
            raise ValueError(f"{name}: negative probability {f} for {k!r}")
        if f < 0.0:
            flags.append(f"{name}:tiny_negative_clipped")
            f = 0.0
        clean[key] = clean.get(key, 0.0) + f
    total = sum(clean.values())
    if total <= _NEG_TOL:
        flags.append(f"{name}:prior_applied")
        return dict(prior)
    if abs(total - 1.0) > _PROB_SUM_TOL:
        flags.append(f"{name}:probabilities_renormalized")
    clean = {k: v / total for k, v in clean.items()}
    return clean


class RawSurveyProfile(ContractModel):
    """Raw survey answers for one survey respondent (canonical-ID namespace).

    Field names mirror data_survey_for_llm.csv semantics; values keep the
    original categories — no unit conversion happens here.
    """

    person_id: str
    household_id: str
    building_id: str | None = None

    comfort_winter: str | None = None
    comfort_summer: str | None = None
    heating_system_set_point: str | None = None  # frequency category
    temperature_range_set_point_change: str | None = None  # DR tolerance class
    willingness_change_set_point_morning: str | None = None
    willingness_change_set_point_afternoon: str | None = None
    willingness_change_set_point_evening: str | None = None
    willingness_change_set_point_night: str | None = None
    heating_control: str | None = None  # Collective/Individual context
    heating_system_set_point_control: str | None = None  # delegation preference
    heating_habit_flags: list[str] = Field(default_factory=list)
    cooling_needs_source: str | None = None  # original multi-select text
    heating_system_set_point_change_time: str | None = None  # retained, unused
    willingness_DR: str | None = None  # background, not double-weighted

    # Explicit comfort reference override for fictional fixtures / chosen
    # priors. If absent, params' declared prior applies.
    T_pref_C: float | None = None
    comfort_low_C: float | None = None
    comfort_high_C: float | None = None
    comfort_source: str | None = None

    quality_flags: list[str] = Field(default_factory=list)


class PredictedHouseholdProfile(ContractModel):
    """Categorical probability predictions for one household/person.

    Mirrors the predicted_*_prob_* columns of the HVAC flexibility dataset:
    keys are category names (canonicalized), values are probabilities.
    """

    household_id: str
    person_id: str | None = None
    building_id: str | None = None

    heating_dr_willingness: dict[str, float] | None = None
    set_point_willingness: dict[str, dict[str, float]] | None = None
    temperature_set_point_change: dict[str, float] | None = None
    heating_system_set_point: dict[str, float] | None = None

    T_pref_C: float | None = None
    comfort_low_C: float | None = None
    comfort_high_C: float | None = None
    comfort_source: str | None = None

    model_version: str | None = None
    id_namespace: str | None = None
    quality_flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_windows(self) -> "PredictedHouseholdProfile":
        if self.set_point_willingness:
            for w in self.set_point_willingness:
                if w not in TIME_WINDOW_NAMES:
                    raise ValueError(
                        f"set_point_willingness window {w!r} not in {TIME_WINDOW_NAMES}"
                    )
        return self


class ResidentTraits(ContractModel):
    """Persistent per-person traits. Sampled once per (replicate, entity)."""

    person_id: str
    household_id: str
    building_id: str | None = None

    T_pref_C: float
    comfort_low_C: float
    comfort_high_C: float
    comfort_source: str

    adjust_propensity: float = 0.5
    adjust_category: str | None = None

    dr_willingness_category: str | None = None
    dr_accept_propensity: float = 0.0
    dr_delta_class: str = "0"
    dr_delta_interval_K: tuple[float, float] = (0.0, 0.0)

    period_classes: dict[str, str | None] = Field(default_factory=dict)
    period_propensities: dict[str, float] = Field(default_factory=dict)

    heating_habit_flags: list[str] = Field(default_factory=list)
    habit_multiplier: float = 1.0
    delegation: str | None = None  # informational only, grants no permission
    heating_control_context: str | None = None

    comfort_winter_label: str | None = None
    comfort_summer_label: str | None = None
    willingness_dr_label: str | None = None
    label_lambda_multiplier: float = 1.0

    trait_source: dict[str, str] = Field(default_factory=dict)
    quality_flags: list[str] = Field(default_factory=list)


def _map_propensity(
    category: str | None,
    mapping: dict[str, float],
    unknown_default: float,
) -> float:
    if category is None:
        return unknown_default
    return float(mapping.get(category, unknown_default))


def _resolve_comfort(
    t_pref: float | None,
    low: float | None,
    high: float | None,
    source: str | None,
    params: SurveyFeedbackV0Params,
) -> tuple[float, float, float, str]:
    tp = t_pref if t_pref is not None else params.T_pref_C
    lo = low if low is not None else params.comfort_low_C
    hi = high if high is not None else params.comfort_high_C
    src = source or (
        "fixture_explicit" if t_pref is not None or low is not None
        else params.comfort_reference_source
    )
    if not (lo < hi):
        raise ValueError("comfort_low_C must be < comfort_high_C")
    return float(tp), float(lo), float(hi), src


def _label_multiplier(
    winter_label: str | None, params: SurveyFeedbackV0Params
) -> float:
    """Optional comfort-label scenario effect on response speed.

    Off unless ``params.comfort_label_scenario`` names the scenario. The label
    is never turned into a temperature offset.
    """
    if params.comfort_label_scenario != "comfort_label_response_v1":
        return 1.0
    if winter_label is None:
        return 1.0
    key = winter_label.strip().lower()
    return float(params.comfort_label_lambda_multiplier.get(key, 1.0))


def derive_traits(
    profile: RawSurveyProfile | PredictedHouseholdProfile | ResidentTraits | dict,
    params: SurveyFeedbackV0Params,
    rng: RngRegistry,
) -> ResidentTraits:
    """Derive persistent traits from a supported profile.

    Persistent classes are drawn exactly once on the ``traits`` stream keyed by
    person_id; event-level propensities are mapped deterministically from the
    trait afterwards (one draw per trait, not per event).
    """
    if isinstance(profile, ResidentTraits):
        return profile
    if isinstance(profile, dict):
        profile = dict(profile)
        kind = profile.pop("kind", None) or profile.pop("profile_kind", None)
        if kind == "raw_survey_profile":
            profile = RawSurveyProfile.model_validate(profile)
        elif kind == "predicted_household_profile":
            profile = PredictedHouseholdProfile.model_validate(profile)
        elif kind == "resident_traits":
            return ResidentTraits.model_validate(profile)
        elif kind is not None:
            raise ValueError(f"unknown profile kind {kind!r}")
        else:
            # duck-typing fallback: predicted tables present?
            if "heating_dr_willingness" in profile or "set_point_willingness" in profile:
                profile = PredictedHouseholdProfile.model_validate(profile)
            else:
                profile = RawSurveyProfile.model_validate(profile)

    if isinstance(profile, RawSurveyProfile):
        return _traits_from_raw(profile, params, rng)
    if isinstance(profile, PredictedHouseholdProfile):
        return _traits_from_predicted(profile, params, rng)
    raise TypeError(f"unsupported profile type {type(profile)!r}")


def _traits_from_raw(
    p: RawSurveyProfile, params: SurveyFeedbackV0Params, rng: RngRegistry
) -> ResidentTraits:
    flags = list(p.quality_flags)
    src: dict[str, str] = {}
    entity = p.person_id

    def _cat_or_prior(
        raw: Any, prior: dict[str, float], field: str
    ) -> tuple[str | None, str]:
        cat = canon_category(raw)
        if cat is None:
            flags.append(f"{field}:prior_applied")
            drawn = rng.draw_category(entity, PURPOSE_TRAITS, prior, extra=field)
            return drawn, "prior"
        return cat, "survey"

    # daily-adjust propensity (frequency of touching the setpoint)
    adj_cat, adj_src = _cat_or_prior(
        p.heating_system_set_point, params.prior_adjust_frequency,
        "heating_system_set_point")
    adjust_propensity = _map_propensity(
        adj_cat, params.adjust_frequency_map, params.unknown_period_propensity)
    src["adjust_propensity"] = adj_src + f"({params.adjust_frequency_map_name})"

    # DR willingness (willingness_DR is the only overall DR field in the raw
    # survey; it is used once here and NOT combined again with period answers)
    dr_cat, dr_src = _cat_or_prior(
        p.willingness_DR, params.prior_dr_willingness, "willingness_DR")
    dr_prop = _map_propensity(
        dr_cat, params.dr_acceptance_map, params.unknown_period_propensity)
    src["dr_acceptance"] = dr_src + f"({params.dr_acceptance_map_name})"

    # DR tolerance class (category != comfort band, != daily step)
    tol_cat, tol_src = _cat_or_prior(
        p.temperature_range_set_point_change, params.prior_dr_delta_class,
        "temperature_range_set_point_change")
    tol_cat = tol_cat or "0"
    src["dr_tolerance"] = tol_src

    # per-window willingness
    period_classes: dict[str, str | None] = {}
    period_props: dict[str, float] = {}
    raw_by_window = {
        "morning": p.willingness_change_set_point_morning,
        "afternoon": p.willingness_change_set_point_afternoon,
        "evening": p.willingness_change_set_point_evening,
        "night": p.willingness_change_set_point_night,
    }
    for w, raw in raw_by_window.items():
        cat, csrc = _cat_or_prior(raw, params.prior_period_willingness,
                                  f"willingness_change_set_point_{w}")
        period_classes[w] = cat
        period_props[w] = _map_propensity(
            cat, params.period_willingness_map, params.unknown_period_propensity)
    src["period_propensity"] = csrc + f"({params.period_willingness_map_name})"

    habits = sorted({canon_category(h) or str(h) for h in p.heating_habit_flags})
    habit_mult = 1.0
    for h in habits:
        habit_mult *= float(params.habit_multipliers.get(h, 1.0))

    tp, lo, hi, csrc2 = _resolve_comfort(
        p.T_pref_C, p.comfort_low_C, p.comfort_high_C, p.comfort_source, params)
    src["comfort_reference"] = csrc2

    # Optional comfort-label scenario (off by default); label kept as evidence.
    label_mult = _label_multiplier(p.comfort_winter, params)
    src["comfort_label"] = (
        "survey(assumption_layer)" if params.comfort_label_scenario
        else "survey_evidence_only"
    )

    delegation = canon_category(p.heating_system_set_point_control)
    src["delegation"] = "survey_informational"

    return ResidentTraits(
        person_id=p.person_id, household_id=p.household_id,
        building_id=p.building_id,
        T_pref_C=tp, comfort_low_C=lo, comfort_high_C=hi, comfort_source=csrc2,
        adjust_propensity=adjust_propensity, adjust_category=adj_cat,
        dr_willingness_category=dr_cat, dr_accept_propensity=dr_prop,
        dr_delta_class=tol_cat, dr_delta_interval_K=params.dr_interval(tol_cat),
        period_classes=period_classes, period_propensities=period_props,
        heating_habit_flags=habits, habit_multiplier=habit_mult,
        delegation=delegation,
        heating_control_context=canon_category(p.heating_control),
        comfort_winter_label=p.comfort_winter,
        comfort_summer_label=p.comfort_summer,
        willingness_dr_label=p.willingness_DR,
        label_lambda_multiplier=label_mult,
        trait_source=src, quality_flags=flags,
    )


def _traits_from_predicted(
    p: PredictedHouseholdProfile, params: SurveyFeedbackV0Params, rng: RngRegistry
) -> ResidentTraits:
    flags = list(p.quality_flags)
    src: dict[str, str] = {}
    entity = p.person_id or p.household_id
    person_id = p.person_id or f"{p.household_id}:person0"

    # daily-adjust propensity: optional predicted frequency table
    adj_dist = validate_distribution(
        p.heating_system_set_point, params.prior_adjust_frequency,
        "heating_system_set_point", flags)
    adj_cat = rng.draw_category(entity, PURPOSE_TRAITS, adj_dist,
                                extra="heating_system_set_point")
    adjust_propensity = _map_propensity(
        adj_cat, params.adjust_frequency_map, params.unknown_period_propensity)
    src["adjust_propensity"] = (
        "prediction" if p.heating_system_set_point else "prior"
    ) + f"({params.adjust_frequency_map_name})"

    # DR willingness persistent trait
    dr_dist = validate_distribution(
        p.heating_dr_willingness, params.prior_dr_willingness,
        "heating_dr_willingness", flags)
    dr_cat = rng.draw_category(entity, PURPOSE_TRAITS, dr_dist,
                               extra="heating_dr_willingness")
    dr_prop = _map_propensity(
        dr_cat, params.dr_acceptance_map, params.unknown_period_propensity)
    src["dr_acceptance"] = (
        "prediction" if p.heating_dr_willingness else "prior"
    ) + f"({params.dr_acceptance_map_name})"

    # DR tolerance persistent class
    tol_dist = validate_distribution(
        p.temperature_set_point_change, params.prior_dr_delta_class,
        "temperature_set_point_change", flags)
    tol_cat = rng.draw_category(entity, PURPOSE_TRAITS, tol_dist,
                                extra="temperature_set_point_change")
    src["dr_tolerance"] = "prediction" if p.temperature_set_point_change else "prior"

    # per-window willingness persistent classes
    period_classes: dict[str, str | None] = {}
    period_props: dict[str, float] = {}
    for w in TIME_WINDOW_NAMES:
        raw = (p.set_point_willingness or {}).get(w)
        dist = validate_distribution(
            raw, params.prior_period_willingness,
            f"set_point_willingness_{w}", flags)
        cat = rng.draw_category(entity, PURPOSE_TRAITS, dist,
                                extra=f"set_point_willingness_{w}")
        period_classes[w] = cat
        period_props[w] = _map_propensity(
            cat, params.period_willingness_map, params.unknown_period_propensity)
    src["period_propensity"] = (
        "prediction" if p.set_point_willingness else "prior"
    ) + f"({params.period_willingness_map_name})"

    tp, lo, hi, csrc2 = _resolve_comfort(
        p.T_pref_C, p.comfort_low_C, p.comfort_high_C, p.comfort_source, params)
    src["comfort_reference"] = csrc2
    src["comfort_label"] = "not_available_in_prediction"
    src["delegation"] = "not_available_in_prediction"

    return ResidentTraits(
        person_id=person_id, household_id=p.household_id,
        building_id=p.building_id,
        T_pref_C=tp, comfort_low_C=lo, comfort_high_C=hi, comfort_source=csrc2,
        adjust_propensity=adjust_propensity, adjust_category=adj_cat,
        dr_willingness_category=dr_cat, dr_accept_propensity=dr_prop,
        dr_delta_class=tol_cat, dr_delta_interval_K=params.dr_interval(tol_cat),
        period_classes=period_classes, period_propensities=period_props,
        heating_habit_flags=[], habit_multiplier=1.0,
        delegation=None, heating_control_context=None,
        comfort_winter_label=None, comfort_summer_label=None,
        willingness_dr_label=None,
        label_lambda_multiplier=1.0,
        trait_source=src, quality_flags=flags,
    )
