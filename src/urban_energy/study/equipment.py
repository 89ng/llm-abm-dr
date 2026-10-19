"""Space-heating equipment identification (v2 handoff, group B).

``survey_primary_v1`` resolves the *primary space-heating* carrier and
technology from the survey answers. Domestic hot water and heat-pump
ownership are recorded as separate evidence and never substitute for the
primary system. The legacy QB-first behaviour remains available as
``legacy_qb_first_v1``.

Decision table (survey_primary_v1):

============================================ ============================
case                                       status / carrier
============================================ ============================
explicit "No heat generator"               ``no_heat_generator`` (excluded
                                           from equipped experiments)
source known + informative compatible      ``resolved``
system
source known + informative conflicting     ``conflict`` -> carrier unknown
system
source known + missing/uninformative       ``resolved`` +
system                                     ``system_uninformative``
source missing + discriminating system     ``assumption_resolved``
(hp/electric/district only)
source missing + boiler/stove/others/      ``unknown``
missing
composite source without shares            ``composite_unresolved`` ->
                                           unknown
both missing + ``qb_equipment_fallback``   ``annotated_qb_proxy`` (raw QB
                                           labels preserved)
============================================ ============================

``unknown``/``other`` carriers keep the ``thermal_only_unknown`` strategy:
their conversion factor 1.0 is a *delivered-energy accounting equivalent*
and can never justify an electricity-savings claim.

Accounting-only counterfactual scenarios (``gas_accounting``,
``oil_accounting``, ``heat_pump_accounting``) replace the carrier list in
both arms identically; physics trajectories and control conditions are
unchanged because carriers only map delivered heat to final energy.
"""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..parameters.thermal.mapping import carrier_components_from_source

EQUIPMENT_RECIPES = ("legacy_qb_first_v1", "survey_primary_v1")
EQUIPMENT_SCENARIOS = (
    "observed", "gas_accounting", "oil_accounting", "heat_pump_accounting")
UNKNOWN_STRATEGY = "thermal_only_unknown"
PROFILE_SCHEMA = "equipment_profile_v1"
STATUS_ORDER = (
    "resolved", "assumption_resolved", "conflict", "composite_unresolved",
    "unknown", "no_heat_generator", "annotated_qb_proxy")

# Declared engineering constants (not household observations). Identical to
# EngineeringPriors; duplicated by name here so the profile records the
# accounting assumptions actually used.
def _accounting(priors) -> dict[str, dict[str, float]]:
    return {
        "heat_pump": {"cop": priors.heat_pump_cop},
        "electricity": {"cop": priors.direct_electric_cop},
        "gas": {"efficiency": priors.gas_efficiency},
        "oil": {"efficiency": priors.oil_efficiency},
        "biomass": {"efficiency": priors.biomass_efficiency},
        "district": {"efficiency": priors.district_efficiency},
        "other": {"efficiency": priors.other_efficiency},
        "unknown": {"efficiency": priors.unknown_efficiency},
    }


# Survey system labels -> carrier set compatible with that appliance.
# Empty set = uninformative (missing, "Others", "Don't know").
_SYSTEM_COMPATIBLE: dict[str, set[str]] = {
    "boiler": {"gas", "oil", "biomass", "other"},
    "electric heating": {"electricity"},
    "heat pump": {"electricity"},
    "heat exchanger (incl. district)": {"district"},
    "stove heating": {"biomass", "other"},
    "others": set(),
}
# Systems that alone determine the carrier when the source is missing.
_SYSTEM_DISCRIMINATING = {
    "electric heating": ("electricity", "direct_electric"),
    "heat pump": ("electricity", "heat_pump"),
    "heat exchanger (incl. district)": ("district", "district_heat_exchanger"),
}
_SOURCE_UNKNOWN_TOKENS = {"", "don't know", "dont know", "unknown",
                          "not determined", "n/a", "na", "other"}
_NO_HEAT_TOKENS = {"no heat generator", "no heating", "none"}


def _norm(value: Any) -> str:
    return " ".join(str(value if value is not None else "").strip().lower()
                    .split())


def _carriers_to_json(components) -> tuple[list[dict], str, bool]:
    out = []
    for c in components:
        d = c.model_dump(mode="json")
        out.append(d)
    carrier = out[0]["carrier"] if out else "unknown"
    is_hp = any("heat_pump" in (c.get("provenance") or "") for c in out)
    return out, carrier, is_hp


def resolve_equipment(survey_row: Mapping[str, Any],
                      matched_row: Mapping[str, Any],
                      *, recipe: str, priors,
                      qb_equipment_fallback: bool = False) -> dict[str, Any]:
    """Resolve one household's primary space-heating equipment."""
    if recipe not in EQUIPMENT_RECIPES:
        raise ValueError(f"unknown equipment_recipe {recipe!r}")
    assumptions = _accounting(priors)
    survey_source = (survey_row or {}).get("energy_source_space_heating")
    survey_system = (survey_row or {}).get("space_heating_system")
    dhw_source = (survey_row or {}).get("energy_source_hot_water")
    ownership = (survey_row or {}).get("heat_pumps_has")
    qb_source = matched_row.get("qb_source_heating")
    qb_system = matched_row.get("qb_system_heating")

    evidence = {
        "survey_primary_source": survey_source,
        "survey_primary_system": survey_system,
        "survey_hot_water_source": dhw_source,
        "heat_pump_ownership": ownership,
        "qb_source_heating": qb_source,
        "qb_system_heating": qb_system,
    }
    flags: list[str] = []

    if recipe == "legacy_qb_first_v1":
        components, cflags = carrier_components_from_source(
            qb_source or survey_source, qb_system or survey_system,
            hp_cop=priors.heat_pump_cop)
        carriers, carrier, is_hp = _carriers_to_json(components)
        for c in carriers:
            c["provenance"] = f"{c.get('provenance','')};legacy_qb_first_v1"
        return {"recipe": recipe, "status": "resolved",
                "carrier": carrier, "is_heat_pump": is_hp,
                "carriers": carriers, "evidence": evidence,
                "quality_flags": cflags + ["legacy_qb_first_ordering"],
                "included_in_equipped_experiment":
                    "no heat generator" not in _norm(qb_system or survey_system),
                "no_heat_generator":
                    "no heat generator" in _norm(qb_system or survey_system)}

    # ---- survey_primary_v1 -------------------------------------------------
    src_norm, sys_norm = _norm(survey_source), _norm(survey_system)
    no_heat = (sys_norm in _NO_HEAT_TOKENS
               or src_norm in _NO_HEAT_TOKENS)
    if no_heat:
        return {"recipe": recipe, "status": "no_heat_generator",
                "carrier": "unknown", "is_heat_pump": False,
                "carriers": [], "evidence": evidence,
                "quality_flags": ["explicit_no_heating_device"],
                "included_in_equipped_experiment": False,
                "no_heat_generator": True}

    src_components, src_flags = carrier_components_from_source(
        survey_source, survey_system, hp_cop=priors.heat_pump_cop)
    src_carriers, src_carrier, src_hp = _carriers_to_json(src_components)
    flags += src_flags
    composite = "/" in str(survey_source or "")
    # A label is *known* only when it maps to a real carrier. Unmapped labels
    # ("I don't know", "Solar (thermal)", ...) fall through to the
    # discriminating-system/unknown path — they are absences of evidence,
    # not conflicts between two pieces of evidence.
    source_known = (src_carrier != "unknown"
                    and src_norm not in _SOURCE_UNKNOWN_TOKENS
                    and not composite)
    system_set = _SYSTEM_COMPATIBLE.get(sys_norm, set())
    system_informative = sys_norm in _SYSTEM_COMPATIBLE and bool(system_set)
    status = "resolved"
    carriers, carrier, is_hp = src_carriers, src_carrier, src_hp
    technology = sys_norm or "unspecified"

    if composite:
        status = "composite_unresolved"
        carrier = "unknown"
        flags.append("composite_source_without_shares_unknown")
    elif not source_known:
        disc = _SYSTEM_DISCRIMINATING.get(sys_norm)
        if disc is not None:
            carrier, tech_key = disc
            status = "assumption_resolved"
            flags.append("carrier_from_discriminating_system_only")
            carriers = [_component(carrier, tech_key, assumptions,
                                   provenance="system_only_assumption")]
            is_hp = tech_key == "heat_pump"
        elif qb_equipment_fallback and (_norm(qb_source) not in _SOURCE_UNKNOWN_TOKENS
                                        or _norm(qb_system) not in _SOURCE_UNKNOWN_TOKENS):
            status = "annotated_qb_proxy"
            qcomp, qflags = carrier_components_from_source(
                qb_source, qb_system, hp_cop=priors.heat_pump_cop)
            carriers, carrier, is_hp = _carriers_to_json(qcomp)
            flags += qflags + ["qb_proxy_fallback_explicit_opt_in"]
        else:
            status = "unknown"
            carrier = "unknown"
            is_hp = False
            carriers = [_component("unknown", "unknown", assumptions,
                                   provenance="thermal_only_unknown")]
            if _norm(qb_source) not in _SOURCE_UNKNOWN_TOKENS or \
                    _norm(qb_system) not in _SOURCE_UNKNOWN_TOKENS:
                flags.append("qb_fallback_available_but_disabled")
    else:
        if system_informative and src_carrier not in system_set:
            status = "conflict"
            carrier = "unknown"
            is_hp = False
            flags.append("survey_source_system_conflict")
            carriers = [_component("unknown", "conflict", assumptions,
                                   provenance="conflicting_source_system")]
        elif not system_informative:
            flags.append("system_uninformative_source_primary")
    if src_hp and status in ("resolved",):
        technology = "heat_pump"
    if _norm(ownership) == "yes" and not is_hp:
        flags.append("heat_pump_ownership_but_not_primary")
    if _norm(ownership) == "no" and is_hp:
        flags.append("primary_heat_pump_ownership_denied")
    # Apply declared conversion factors to every component.
    for c in carriers:
        _apply_accounting(c, assumptions, is_hp=is_hp and c["carrier"] == "electricity")
    return {"recipe": recipe, "status": status,
            "carrier": carrier, "is_heat_pump": is_hp,
            "technology": technology,
            "carriers": carriers, "evidence": evidence,
            "quality_flags": flags,
            "included_in_equipped_experiment": True,
            "no_heat_generator": False}


def _component(carrier: str, technology: str, assumptions,
               *, provenance: str) -> dict:
    c = {"carrier": carrier, "share": 1.0, "cop_model": "constant",
         "cop": 1.0, "cop_a": None, "cop_b": None, "cop_min": None,
         "cop_max": None, "efficiency": 1.0,
         "provenance": provenance}
    _apply_accounting(c, assumptions, is_hp=technology == "heat_pump")
    return c


def _apply_accounting(component: dict, assumptions, *, is_hp: bool) -> None:
    carrier = component["carrier"]
    if carrier == "electricity":
        component["cop"] = (assumptions["heat_pump"]["cop"] if is_hp
                            else assumptions["electricity"]["cop"])
    else:
        component["efficiency"] = assumptions.get(
            carrier, assumptions["other"])["efficiency"]
    if carrier in ("unknown", "other"):
        component["provenance"] = (
            f"{component.get('provenance','')};accounting_equivalent_only"
            "_not_measured_final_energy")


def counterfactual_carriers(equipment_scenario: str, priors) -> list[dict]:
    """Accounting-only scenario carriers; physics stays identical."""
    assumptions = _accounting(priors)
    if equipment_scenario == "gas_accounting":
        return [_component("gas", "counterfactual_gas_boiler", assumptions,
                           provenance="counterfactual_accounting_only:gas")]
    if equipment_scenario == "oil_accounting":
        return [_component("oil", "counterfactual_oil_boiler", assumptions,
                           provenance="counterfactual_accounting_only:oil")]
    if equipment_scenario == "heat_pump_accounting":
        return [_component("electricity", "heat_pump", assumptions,
                           provenance="counterfactual_accounting_only:heat_pump")]
    if equipment_scenario == "observed":
        raise ValueError("observed scenario uses resolved carriers")
    raise ValueError(f"unknown equipment_scenario {equipment_scenario!r}")


def effective_carriers(resolution: Mapping[str, Any], equipment_scenario: str,
                       priors) -> list[dict]:
    """Carriers used in configs for the declared equipment scenario."""
    if equipment_scenario == "observed":
        carriers = resolution.get("carriers") or [
            _component("unknown", "unknown", _accounting(priors),
                       provenance="thermal_only_unknown")]
        return carriers
    return counterfactual_carriers(equipment_scenario, priors)


def freeze_equipment_profile(
        *, recipe: str, household_ids: Sequence[str],
        matched_by_hid: Mapping[str, Mapping[str, Any]],
        survey_by_hid: Mapping[str, Mapping[str, Any]], priors,
        qb_equipment_fallback: bool = False) -> dict:
    """Freeze the equipment identification for one matrix."""
    from collections import Counter
    if recipe not in EQUIPMENT_RECIPES:
        raise ValueError(f"unknown equipment_recipe {recipe!r}")
    households: dict[str, Any] = {}
    status_counts: Counter = Counter()
    carrier_counts: Counter = Counter()
    for hid in map(str, household_ids):
        res = resolve_equipment(survey_by_hid.get(hid) or {},
                                matched_by_hid[hid], recipe=recipe,
                                priors=priors,
                                qb_equipment_fallback=qb_equipment_fallback)
        res["household_id"] = hid
        status_counts[res["status"]] += 1
        carrier_counts[res["carrier"]] += 1
        households[hid] = res
    return {
        "schema": PROFILE_SCHEMA,
        "equipment_recipe": recipe,
        "unknown_strategy": UNKNOWN_STRATEGY,
        "qb_equipment_fallback": bool(qb_equipment_fallback),
        "equipment_scenarios_supported": list(EQUIPMENT_SCENARIOS),
        "accounting_assumptions": {
            k: dict(v) for k, v in _accounting(priors).items()},
        "engineering_priors_version": priors.version,
        "households": households,
        "counts": {"status": dict(status_counts),
                   "carrier": dict(carrier_counts)},
        "interpretation": {
            "ownership": "heat_pump_ownership is recorded evidence only; "
                         "it never replaces the primary space-heating system",
            "hot_water": "domestic hot water source is evidence only; it is "
                         "never used for space-heating accounting",
            "accounting_only": "gas/oil/heat_pump scenarios change final-energy "
                               "bookkeeping in both arms identically; physics "
                               "and control trajectories are unchanged",
            "unknown": "unknown/other factors are delivered-energy accounting "
                       "equivalents and never justify electricity savings",
        },
    }


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def equipment_profile_sha256(profile: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(profile)).hexdigest()


def write_equipment_profile(profile: Mapping[str, Any],
                            path: str | Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(json.dumps(profile, indent=2, sort_keys=True,
                               allow_nan=False).encode("utf-8") + b"\n")
    tmp.replace(path)
    return equipment_profile_sha256(profile)


def load_equipment_profile(path: str | Path,
                           expected_sha256: str | None = None) -> dict:
    profile = json.loads(Path(path).read_text())
    if profile.get("schema") != PROFILE_SCHEMA:
        raise ValueError("equipment profile schema mismatch")
    digest = equipment_profile_sha256(profile)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("frozen equipment profile content changed")
    if profile.get("equipment_recipe") not in EQUIPMENT_RECIPES:
        raise ValueError("equipment profile recipe unknown")
    return profile


def audit_equipment(matched_by_hid: Mapping[str, Mapping[str, Any]],
                    survey_by_hid: Mapping[str, Mapping[str, Any]], priors,
                    *, recipe: str = "survey_primary_v1",
                    qb_equipment_fallback: bool = False,
                    output_csv: str | Path | None = None,
                    ) -> dict[str, Any]:
    """Full-candidate audit (all rows incl. rejected), counts per status."""
    from collections import Counter
    records = []
    status_counts: Counter = Counter()
    carrier_counts: Counter = Counter()
    included = 0
    for hid in sorted(matched_by_hid, key=lambda x: int(x)):
        res = resolve_equipment(survey_by_hid.get(hid) or {},
                                matched_by_hid[hid], recipe=recipe,
                                priors=priors,
                                qb_equipment_fallback=qb_equipment_fallback)
        res["household_id"] = hid
        records.append(res)
        status_counts[res["status"]] += 1
        carrier_counts[res["carrier"]] += 1
        included += bool(res["included_in_equipped_experiment"])
    if output_csv is not None:
        path = Path(output_csv)
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = ["household_id", "status", "carrier", "is_heat_pump",
                  "technology", "included_in_equipped_experiment",
                  "survey_primary_source", "survey_primary_system",
                  "survey_hot_water_source", "heat_pump_ownership",
                  "qb_source_heating", "qb_system_heating", "quality_flags"]
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for r in records:
                writer.writerow({
                    "household_id": r["household_id"], "status": r["status"],
                    "carrier": r["carrier"], "is_heat_pump": r["is_heat_pump"],
                    "technology": r.get("technology"),
                    "included_in_equipped_experiment":
                        r["included_in_equipped_experiment"],
                    **{k: r["evidence"].get(k) for k in
                       ("survey_primary_source", "survey_primary_system",
                        "survey_hot_water_source", "heat_pump_ownership",
                        "qb_source_heating", "qb_system_heating")},
                    "quality_flags": ";".join(r["quality_flags"])})
    return {
        "equipment_recipe": recipe,
        "unknown_strategy": UNKNOWN_STRATEGY,
        "qb_equipment_fallback": qb_equipment_fallback,
        "candidates": len(records),
        "included_in_equipped_experiment": included,
        "status_counts": {k: status_counts.get(k, 0) for k in STATUS_ORDER},
        "carrier_counts": dict(carrier_counts),
        "flag_counts": dict(Counter(
            f for r in records for f in r["quality_flags"])),
        "records": records,
    }


def load_survey_rows(data_root: str | Path) -> list[dict[str, str]]:
    """Raw survey rows in file order (crosswalk source_row_index indexing)."""
    path = (Path(data_root)
            / "raw/households/data_survey_for_llm.csv")
    with path.open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def survey_by_household(crosswalk: Mapping[str, Mapping[str, Any]],
                        survey_rows: Sequence[Mapping[str, str]]
                        ) -> dict[str, Mapping[str, str]]:
    """Map household_id -> raw survey row via the verified crosswalk."""
    out = {}
    for hid, row in crosswalk.items():
        i = int(row["source_row_index"])
        out[str(hid)] = survey_rows[i]
    return out
