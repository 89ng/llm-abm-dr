"""Strict legacy-CSV adapter and immutable study profile construction.

This module only constructs inputs. The existing survey policy emits intent;
DRSessionManager and the normal runner remain the sole execution layer.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from urban_energy.behavior.adapters.crosswalk import CrosswalkRow, verify_crosswalk
from urban_energy.behavior.adapters.trace import sha256_file
from urban_energy.behavior.survey_feedback.profiles import (
    PredictedHouseholdProfile, RawSurveyProfile, ResidentTraits,
    derive_propensities, derive_traits,
)
from urban_energy.behavior.survey_feedback.rng import PURPOSE_TRAITS, RngRegistry
from urban_energy.parameters.behavior.survey_feedback import SurveyFeedbackV0Params

VERSION = "real_csv_frozen_profiles_v1"
UNKNOWN = {"", "i dont know", "i don't know", "don't know", "dont know",
           "no answer", "unknown", "n/a", "na", "null", "none"}
WINDOW_FIELDS = {
    "morning": "willingness_change_set_point_morning_6am-11am",
    "afternoon": "willingness_change_set_point_afternoon_11am-4pm",
    "evening": "willingness_change_set_point_evening_4pm-8pm",
    "night": "willingness_change_set_point_Night_8pm-6am",
}
FREQUENCY = {"always": "always", "sometimes": "sometimes", "rarely": "rarely",
             "never": "never"}
PERIOD = {"mostly": "mostly", "sometime": "sometime", "rarely": "rarely",
          "never": "never"}
TOLERANCE = {"0°c / 0°f": "0", "1-2°c / 2-4°f": "1_2",
             "3-4°c / 5-7°f": "3_4", "more than 4°c / 7°f": "gt_4"}
WILLINGNESS = {
    "very likely- i would be happy to adjust my usage": "very_likely",
    "somewhat likely - i would consider if it does not inconvinience me": "somewhat_likely",
    "not sure-i need more information": "not_sure",
    "non likely - i would prefer not to adjust my usage": "non_likely",
}
COMFORT = {v: v.replace(" ", "_") for v in (
    "very uncomfortable", "somewhat uncomfortable", "moderately comfortable",
    "somewhat comfortable", "very comfortable")}
CONTROL = {"collective": "collective", "individual": "individual"}
DELEGATION = {"allow hems to control the operation": "hems_delegated",
              "complete control": "complete_control", "partial control": "partial_control"}
CHANGE_TIME = {"less than 1 hour": "less_than_1h", "few hours (eg 3-4 hours)": "few_hours",
               "by one day": "one_day", "more than one day": "more_than_one_day"}
HABITS = {"i switch on heating only when at home": "heat_only_when_home",
          "when i am not at home, i sometimes leave the heating on": "sometimes_heat_when_away",
          "i set timers or smart controls to adjust heating": "timers_or_smart_controls",
          "i do not use heating regularly": "heating_not_regular"}
RAW_MAPS = {
    "comfort_winter": COMFORT, "comfort_summer": COMFORT,
    "heating_system_set_point": FREQUENCY,
    "temperature_range_set_point_change": TOLERANCE,
    "willingness_DR": WILLINGNESS, "Heating_control": CONTROL,
    "heating_system_set_point_control": DELEGATION,
    "heating_system_set_point_change_time": CHANGE_TIME,
    **{f: PERIOD for f in WINDOW_FIELDS.values()},
}
PROBABILITY_COLUMNS = {
    "heating_dr_willingness": {c: f"heating_dr_willingness_prob_{c}"
                               for c in ("always", "sometimes", "rarely_never")},
    **{f"set_point_willingness_{w}": {c: f"set_point_willingness_{w}_prob_{c}"
          for c in ("mostly", "sometime", "rarely_never")} for w in WINDOW_FIELDS},
    "temperature_set_point_change": {
        "0": "temperature_set_point_change_prob_0_c__0_f",
        "1_2": "temperature_set_point_change_prob_1_2_c__2_4_f",
        "3plus": "temperature_set_point_change_prob_3plus_c__5plus_f"},
}
PREDICTED_CLASS_MAPS = {
    "heating_dr_willingness": {"always": "always", "sometimes": "sometimes",
                               "rarely/never": "rarely_never"},
    **{f"set_point_willingness_{w}": {"mostly": "mostly", "sometime": "sometime",
          "rarely/never": "rarely_never"} for w in WINDOW_FIELDS},
    "temperature_set_point_change": {"0 c / 0 f": "0", "1-2 c / 2-4 f": "1_2",
                                      "3+ c / 5+ f": "3plus"},
}


def _token(value: Any) -> str:
    return " ".join(str(value if value is not None else "").strip().lower()
                    .replace("’", "'").split())


def normalize_option(value: Any, mapping: Mapping[str, str], name: str) -> str | None:
    """Recognized missing responses become None; unseen responses always fail."""
    token = _token(value)
    if token in UNKNOWN:
        return None
    if token not in mapping:
        raise ValueError(f"{name}: unrecognized category {value!r}")
    return mapping[token]


def normalize_habits(value: Any) -> list[str]:
    if _token(value) in UNKNOWN:
        return []
    flags = [normalize_option(v, HABITS, "cooling_needs") for v in str(value).split(";")]
    if any(v is None for v in flags):
        raise ValueError("cooling_needs: unknown marker mixed with a substantive response")
    return sorted(set(flags))


def strict_distribution(raw: Mapping[str, Any], allowed: set[str], name: str,
                        flags: list[str] | None = None) -> dict[str, float]:
    """Reject missing, extra, negative, nonfinite, zero or non-unit tables.

    Only floating rounding within 1e-6 of unity is normalized. All other
    defects stop construction; no implicit probability prior is substituted.
    """
    if set(raw) != allowed:
        raise ValueError(f"{name}: probability categories differ: {sorted(set(raw) ^ allowed)}")
    clean = {}
    for key, value in raw.items():
        try:
            number = float(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{name}: invalid probability for {key}") from exc
        if not math.isfinite(number) or number < 0 or number > 1:
            raise ValueError(f"{name}: illegal probability for {key}: {number}")
        clean[key] = number
    total = math.fsum(clean.values())
    if total <= 0 or abs(total - 1) > 1e-6:
        raise ValueError(f"{name}: probability sum {total} outside unit-sum tolerance 1e-6")
    if total != 1 and flags is not None:
        flags.append(f"{name}:roundoff_normalized")
    return {k: v / total for k, v in clean.items()}


@dataclass(frozen=True)
class NormalizedProfile:
    source_version: str
    profile: RawSurveyProfile | PredictedHouseholdProfile
    evidence: dict[str, Any]
    quality_flags: tuple[str, ...] = ()


@dataclass
class NormalizedInputs:
    predicted: dict[str, NormalizedProfile]
    raw: dict[str, NormalizedProfile]
    audit: dict[str, Any]
    crosswalk: dict[str, dict]


def normalize_raw(row: Mapping[str, Any], identity: Mapping[str, str]) -> NormalizedProfile:
    missing_columns = set(RAW_MAPS) | {"cooling_needs"}
    missing_columns -= set(row)
    if missing_columns:
        raise ValueError(f"raw survey missing fields: {sorted(missing_columns)}")
    normalized = {f: normalize_option(row[f], mapping, f) for f, mapping in RAW_MAPS.items()}
    flags = [f"{f}:recognized_missing" for f, v in normalized.items() if v is None]
    habits = normalize_habits(row["cooling_needs"])
    if _token(row["cooling_needs"]) in UNKNOWN:
        flags.append("cooling_needs:recognized_missing")
    profile = RawSurveyProfile(
        person_id=identity["runtime_agent_id"], household_id=identity["household_id"],
        building_id=identity.get("building_id") or None,
        comfort_winter=normalized["comfort_winter"], comfort_summer=normalized["comfort_summer"],
        heating_system_set_point=normalized["heating_system_set_point"],
        temperature_range_set_point_change=normalized["temperature_range_set_point_change"],
        willingness_DR=normalized["willingness_DR"],
        heating_control=normalized["Heating_control"],
        heating_system_set_point_control=normalized["heating_system_set_point_control"],
        heating_system_set_point_change_time=normalized["heating_system_set_point_change_time"],
        heating_habit_flags=habits, cooling_needs_source=str(row["cooling_needs"]),
        quality_flags=flags,
        **{f"willingness_change_set_point_{w}": normalized[f] for w, f in WINDOW_FIELDS.items()},
    )
    evidence = {f: {"raw": row[f], "normalized": normalized[f], "source": "survey"}
                for f in RAW_MAPS}
    evidence["cooling_needs"] = {"raw": row["cooling_needs"], "normalized": habits,
                                 "source": "survey_heating_habits"}
    return NormalizedProfile("raw_survey_v1", profile, evidence, tuple(flags))


def normalize_predicted(row: Mapping[str, Any], identity: Mapping[str, str]) -> NormalizedProfile:
    flags: list[str] = ["heating_system_set_point:no_prediction_explicit_prior"]
    expected = {c for cols in PROBABILITY_COLUMNS.values() for c in cols.values()}
    actual = {c for c in row if "_prob_" in c}
    if actual != expected:
        raise ValueError(f"prediction probability columns differ: {sorted(actual ^ expected)}")
    distributions, evidence = {}, {}
    for name, columns in PROBABILITY_COLUMNS.items():
        dist = strict_distribution({k: row[c] for k, c in columns.items()}, set(columns), name, flags)
        distributions[name] = dist
        class_field = f"{name}_predicted_class"
        if class_field not in row:
            raise ValueError(f"missing predicted class column {class_field}")
        declared_class = normalize_option(row[class_field], PREDICTED_CLASS_MAPS[name], class_field)
        if declared_class is None:
            raise ValueError(f"{class_field}: missing declared predicted class")
        maximum = max(dist.values())
        if not math.isclose(dist[declared_class], maximum, abs_tol=1e-12):
            flags.append(f"{class_field}:differs_from_probability_argmax")
        evidence[name] = {"raw_probabilities": {c: row[c] for c in columns.values()},
                          "normalized_probabilities": dist, "source": "prediction",
                          "declared_class_raw": row[class_field],
                          "declared_class_normalized": declared_class}
    context = normalize_option(row.get("Heating_control"), CONTROL, "Heating_control")
    evidence["Heating_control"] = {"raw": row.get("Heating_control"), "normalized": context,
                                    "source": "household_context_informational"}
    profile = PredictedHouseholdProfile(
        person_id=identity["runtime_agent_id"], household_id=identity["household_id"],
        building_id=identity.get("building_id") or None,
        heating_dr_willingness=distributions["heating_dr_willingness"],
        set_point_willingness={w: distributions[f"set_point_willingness_{w}"] for w in WINDOW_FIELDS},
        temperature_set_point_change=distributions["temperature_set_point_change"],
        model_version="archived_household_predictions_hash_bound", id_namespace="legacy_household_v0",
        quality_flags=flags,
    )
    return NormalizedProfile("predicted_household_v1", profile, evidence, tuple(flags))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def verify_bound_crosswalk(data_root: str | Path) -> tuple[list[dict], dict]:
    """Recheck all five archived source hashes and every verified identity row."""
    root = Path(data_root)
    expected = json.loads((root / "derived/entity_crosswalk_verify.json").read_text())
    paths = {
        "survey": root / "raw/households/data_survey_for_llm.csv",
        "household": root / "raw/households/hvac_flexibility_household_dataset.csv",
        "qb": root / "raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv",
        "agents": root / "raw/personas/agentsV3.json",
        "trace48h": root / "raw/traces/result48h.csv",
    }
    if not expected.get("ok") or expected.get("failures"):
        raise ValueError("stored crosswalk verification did not pass")
    hashes = {name: sha256_file(path) for name, path in paths.items()}
    if hashes != expected.get("source_hashes"):
        changed = sorted(k for k, v in hashes.items() if expected.get("source_hashes", {}).get(k) != v)
        raise ValueError(f"crosswalk-bound sources changed: {changed}")
    crosswalk_path = root / "derived/entity_crosswalk.csv"
    rows = _read_csv(crosswalk_path)
    for key in ("survey_id", "persona_id", "runtime_agent_id", "household_id", "source_row_index"):
        values = [r[key] for r in rows]
        if len(set(values)) != len(values) or not all(values):
            raise ValueError(f"crosswalk {key}: missing or duplicate values")
    converted = []
    survey, household, qb = (_read_csv(paths[n]) for n in ("survey", "household", "qb"))
    agents = json.loads(paths["agents"].read_text(encoding="utf-8"))
    if not len(rows) == len(survey) == len(household) == len(qb) == len(agents):
        raise ValueError("crosswalk/source row counts differ")
    for row in rows:
        if row["verification_status"] != "verified" or row["source_hash"] != hashes["survey"]:
            raise ValueError("crosswalk row is unverified or has wrong survey hash")
        i = int(row["source_row_index"])
        if not 0 <= i < len(rows):
            raise ValueError("crosswalk source_row_index out of bounds")
        if str(agents[i]["id"]) != row["persona_id"] or str(qb[i]["household_id"]) != row["household_id"]:
            raise ValueError("crosswalk persona/QBuildings household reference changed")
        if (qb[i].get("qb_egid") or "").strip() != row["building_id"]:
            raise ValueError("crosswalk building reference changed")
        converted.append(CrosswalkRow(**{**row, "source_row_index": i,
            "arithmetic_consistent": row["arithmetic_consistent"].lower() == "true",
            "shared_egid": row["shared_egid"].lower() == "true"}))
    report = verify_crosswalk(converted, survey, household)
    if not report["ok"] or report["verified_rows"] != len(rows):
        raise ValueError(f"crosswalk re-verification failed: {report}")
    report.update(source_hashes=hashes, crosswalk_sha256=sha256_file(crosswalk_path),
                  mapping_source="reused_verified_entity_crosswalk_no_arithmetic_join")
    return rows, report


def load_inputs(data_root: str | Path) -> NormalizedInputs:
    """Normalize all source rows; any unforeseen value aborts the audit."""
    root = Path(data_root)
    rows, crosswalk_audit = verify_bound_crosswalk(root)
    survey = _read_csv(root / "raw/households/data_survey_for_llm.csv")
    predicted = _read_csv(root / "raw/households/hvac_flexibility_household_dataset.csv")
    raw_by_id, predicted_by_id = {}, {}
    for identity in rows:
        i, hid = int(identity["source_row_index"]), identity["household_id"]
        raw_by_id[hid] = normalize_raw(survey[i], identity)
        predicted_by_id[hid] = normalize_predicted(predicted[i], identity)
    enumeration = {}
    for name in [*RAW_MAPS, "cooling_needs"]:
        counts = Counter(r[name] for r in survey)
        enumeration[name] = [{"raw": value, "count": count,
            "normalized": (normalize_habits(value) if name == "cooling_needs"
                           else normalize_option(value, RAW_MAPS[name], name)),
            "recognized_missing": _token(value) in UNKNOWN}
            for value, count in sorted(counts.items())]
    predicted_enum, probability_summary = {}, {}
    for name, columns in PROBABILITY_COLUMNS.items():
        field_name = f"{name}_predicted_class"
        predicted_enum[field_name] = [{"raw": value, "count": count,
            "normalized": normalize_option(value, PREDICTED_CLASS_MAPS[name], field_name)}
            for value, count in sorted(Counter(r[field_name] for r in predicted).items())]
        sums = [math.fsum(float(r[c]) for c in columns.values()) for r in predicted]
        vals = [float(r[c]) for c in columns.values() for r in predicted]
        probability_summary[name] = {"rows": len(predicted), "columns": columns,
            "min_probability": min(vals), "max_probability": max(vals),
            "max_abs_sum_error": max(abs(v - 1) for v in sums), "invalid_rows": 0}
    audit = {"version": VERSION, "crosswalk": crosswalk_audit,
        "raw_rows": len(raw_by_id), "predicted_rows": len(predicted_by_id),
        "unrecognized_categories": [], "raw_enumeration": enumeration,
        "predicted_class_enumeration": predicted_enum, "probability_tables": probability_summary,
        "raw_quality_counts": dict(Counter(f for p in raw_by_id.values() for f in p.quality_flags)),
        "predicted_quality_counts": dict(Counter(f for p in predicted_by_id.values() for f in p.quality_flags)),
        "field_scope": "All behavior-policy categories; demographic/address/free-text fields are unused.",
        "raw_unused_fields": sorted(set(survey[0]) - set(RAW_MAPS) - {"id", "cooling_needs"}),
        "predicted_unused_fields": sorted(set(predicted[0]) - {"household_id", "Heating_control"}
             - {c for cs in PROBABILITY_COLUMNS.values() for c in cs.values()}
             - {f"{n}_predicted_class" for n in PROBABILITY_COLUMNS}),
        "missing_strategy": "Known missing raw responses use declared categorical priors; invalid predictions abort.",
        "separation": "Raw and predicted profiles are independent input versions. No raw answers are injected into predicted traits.",
        "coarsened_period_rule": "Keep rarely_never category; explicit period propensity 0.10 is a study assumption.",
        "comfort_label_rule": "Winter/summer labels retained separately as evidence; no directional temperature inference.",
    }
    return NormalizedInputs(predicted_by_id, raw_by_id, audit, {r["household_id"]: r for r in rows})


@dataclass(frozen=True)
class PreferencePrior:
    """One numerical preference draw per entity/replicate; independent of survey labels."""
    distribution: str = "constant"
    mean_C: float = 20.0
    half_range_K: float = 0.0
    low_offset_K: float = 1.0
    high_offset_K: float = 2.0
    source: str = "assumption:study_winter_preference_v1"

    def __post_init__(self):
        if self.distribution not in {"constant", "uniform"}:
            raise ValueError("preference distribution must be constant or uniform")
        if not all(math.isfinite(v) for v in (self.mean_C, self.half_range_K,
                                             self.low_offset_K, self.high_offset_K)):
            raise ValueError("preference parameters must be finite")
        if self.half_range_K < 0 or self.low_offset_K <= 0 or self.high_offset_K <= 0:
            raise ValueError("preference ranges must be nonnegative, comfort offsets positive")
        if self.distribution == "constant" and self.half_range_K:
            raise ValueError("constant preference requires half_range_K=0")


def study_policy_parameters(**overrides: Any) -> dict:
    """Versioned full parameter manifest; no behavior change inside the policy."""
    params = SurveyFeedbackV0Params().model_dump(mode="json")
    params["period_willingness_map"]["rarely_never"] = 0.10
    params["period_willingness_map_name"] = "study_coarsened_period_v1"
    params["parameter_sources"]["coarsened_period_propensity"] = "assumption:rarely_never=0.10"
    params["profile"]["comfort_defaults"] = {
        "T_pref_C": 20.0, "comfort_low_C": 19.0, "comfort_high_C": 22.0,
        "comfort_reference_source": "assumption:study_winter_preference_v1"}
    params.update(overrides)
    return SurveyFeedbackV0Params.model_validate(params).model_dump(mode="json")


@dataclass(frozen=True)
class FrozenProfile:
    traits: ResidentTraits
    policy_profile: dict
    scenario_person: dict
    provenance: dict

    def to_dict(self) -> dict:
        return {"policy_profile": self.policy_profile, "scenario_person": self.scenario_person,
                "provenance": self.provenance}


def freeze_profile(normalized: NormalizedProfile, replicate_id: str, base_seed: int = 20261013,
                   preference: PreferencePrior | None = None,
                   parameters: Mapping[str, Any] | None = None) -> FrozenProfile:
    """Construct a deterministic, order-independent shared profile once.

    Repeated calls with identical arguments reproduce the same frozen values.
    policy_profile carries resident_traits, so the policy consumes these values
    without drawing categories again. Event and hazard RNG streams remain owned
    by the existing policy and are separate from these trait streams.
    """
    preference = preference or PreferencePrior()
    params = SurveyFeedbackV0Params.model_validate(parameters or study_policy_parameters())
    for prior_name, mapping in (
        ("prior_adjust_frequency", params.adjust_frequency_map),
        ("prior_dr_willingness", params.dr_acceptance_map),
        ("prior_period_willingness", params.period_willingness_map),
        ("prior_dr_delta_class", params.dr_delta_intervals_K),
    ):
        distribution = getattr(params.profile.priors, prior_name)
        if not set(distribution).issubset(mapping):
            raise ValueError(f"{prior_name}: unrecognized prior categories")
        strict_distribution(distribution, set(distribution), prior_name)
    rng = RngRegistry(base_seed, str(replicate_id))
    person_id = normalized.profile.person_id or normalized.profile.household_id
    tp = preference.mean_C
    if preference.distribution == "uniform":
        tp = rng.draw_interval(person_id, PURPOSE_TRAITS,
            tp - preference.half_range_K, tp + preference.half_range_K, extra="numerical_comfort_preference_v1")
    profile = normalized.profile.model_copy(update={"T_pref_C": tp,
        "comfort_low_C": tp - preference.low_offset_K,
        "comfort_high_C": tp + preference.high_offset_K, "comfort_source": preference.source})
    traits = derive_traits(profile, params.profile, rng)
    if normalized.source_version == "predicted_household_v1":
        traits = traits.model_copy(update={"heating_control_context":
            normalized.evidence["Heating_control"]["normalized"]})
    # Explicitly fail if custom priors produced a category without a numeric
    # map. This protects against the legacy silent unknown-default fallback.
    for label, category, mapping in (
        ("adjust_category", traits.adjust_category, params.adjust_frequency_map),
        ("dr_willingness", traits.dr_willingness_category, params.dr_acceptance_map),
        ("dr_delta_class", traits.dr_delta_class, params.dr_delta_intervals_K),
        *((f"period:{w}", c, params.period_willingness_map) for w, c in traits.period_classes.items()),
    ):
        if category not in mapping:
            raise ValueError(f"frozen {label} category {category!r} lacks explicit policy mapping")
    policy = {"kind": "resident_traits", **traits.model_dump(mode="json")}
    person = {"person_id": traits.person_id, "household_id": traits.household_id,
              "T_pref_C": traits.T_pref_C, "comfort_low_C": traits.comfort_low_C,
              "comfort_high_C": traits.comfort_high_C, "trait_source": normalized.source_version}
    numeric = derive_propensities(traits, params).model_dump(mode="json")
    provenance = {"normalization_version": VERSION, "input_version": normalized.source_version,
        "base_seed": base_seed, "replicate_id": str(replicate_id), "preference_prior": asdict(preference),
        "rng": "survey_feedback_v0.rng.v1; traits purpose with independent per-field extra",
        "frozen_profile_sha256": hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
        "policy_traits": numeric, "source_evidence": normalized.evidence,
        "quality_flags": list(traits.quality_flags)}
    return FrozenProfile(traits, policy, person, provenance)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--base-seed", type=int, default=20261013)
    parser.add_argument("--replicate-id", default="0")
    args = parser.parse_args(argv)
    inputs = load_inputs(args.data_root)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "category_audit.json").write_text(json.dumps(inputs.audit, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "study_policy_parameters.json").write_text(json.dumps(study_policy_parameters(), indent=2), encoding="utf-8")
    for version, profiles in (("predicted", inputs.predicted), ("raw", inputs.raw)):
        with (out / f"frozen_{version}_replicate_{args.replicate_id}.jsonl").open("w", encoding="utf-8") as handle:
            for hid in sorted(profiles, key=int):
                frozen = freeze_profile(profiles[hid], args.replicate_id, args.base_seed)
                handle.write(json.dumps(frozen.to_dict(), ensure_ascii=False) + "\n")
    print(json.dumps({"raw_rows": len(inputs.raw), "predicted_rows": len(inputs.predicted),
                      "crosswalk_verified": inputs.audit["crosswalk"]["ok"],
                      "unrecognized_categories": [], "out_dir": str(out)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
