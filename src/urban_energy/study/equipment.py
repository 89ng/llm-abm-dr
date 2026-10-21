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
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..parameters.thermal.mapping import carrier_components_from_source

EQUIPMENT_RECIPES = ("legacy_qb_first_v1", "survey_primary_v1")
EQUIPMENT_SCENARIOS = (
    "observed", "gas_accounting", "oil_accounting", "heat_pump_accounting",
    "counterfactual_heat_pump_retrofit")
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
                          "i don't know", "i don’t know", "no answer",
                          "not determined", "not documented", "n/a", "na"}
_NO_HEAT_TOKENS = {"no heat generator", "no heating", "none"}


def _norm(value: Any) -> str:
    raw = str(value if value is not None else "")
    # Unicode-quote tolerant normalization: curly apostrophes and quotes in
    # the original CSV ("I don’t know") must map to the same token.
    raw = (raw.replace("’", "'").replace("‘", "'")
              .replace("“", '"').replace("”", '"'))
    return " ".join(raw.strip().lower().split())


# --- source normalization (v2 decision table, first step) -----------------
# Each token maps to a carrier family + a technology *hint*. The hint is
# what makes "Heat pumps" a heat-pump claim and "Electricity" a mere
# carrier declaration — compatibility is checked against the system,
# BEFORE any carrier components are built.
_SOURCE_TOKENS: dict[str, dict[str, Any]] = {
    "heat pumps": {"carrier": "electricity", "technology": "heat_pump",
                   "ambient": "unspecified"},
    "heat pump": {"carrier": "electricity", "technology": "heat_pump",
                  "ambient": "unspecified"},
    "electricity": {"carrier": "electricity",
                    "technology": "electricity_generic"},
    "gas": {"carrier": "gas", "technology": "fuel"},
    "heating oil": {"carrier": "oil", "technology": "fuel"},
    "oil": {"carrier": "oil", "technology": "fuel"},
    "biomass (wood, pellets)": {"carrier": "biomass", "technology": "fuel"},
    "biomass": {"carrier": "biomass", "technology": "fuel"},
    "wood": {"carrier": "biomass", "technology": "fuel"},
    "wood (pellets)": {"carrier": "biomass", "technology": "fuel"},
    "wood pellets": {"carrier": "biomass", "technology": "fuel"},
    "district heating": {"carrier": "district", "technology": "district"},
    "district heat": {"carrier": "district", "technology": "district"},
    "solar (thermal)": {"carrier": "other", "technology": "solar_thermal"},
    "solar": {"carrier": "other", "technology": "solar_thermal"},
    "solar thermal installation": {"carrier": "other",
                                   "technology": "solar_thermal"},
    "others": {"carrier": "other", "technology": "other_undetermined"},
    "other": {"carrier": "other", "technology": "other_undetermined"},
    # Ambient-source labels (QB). An ambient label alone does not confirm
    # equipment; it only annotates a heat pump declared by the system.
    "air": {"carrier": None, "technology": "ambient", "ambient": "air"},
    "air source": {"carrier": None, "technology": "ambient",
                   "ambient": "air"},
    "geothermal": {"carrier": None, "technology": "ambient",
                   "ambient": "ground"},
    "geothermal probe": {"carrier": None, "technology": "ambient",
                         "ambient": "ground"},
    "geothermal coil": {"carrier": None, "technology": "ambient",
                        "ambient": "ground"},
    "ground source": {"carrier": None, "technology": "ambient",
                      "ambient": "ground"},
}

# System label -> technology family used by the compatibility table.
_SYSTEM_TECH = {
    "boiler": "fuel_boiler",
    "electric heating": "direct_electric",
    "electrical heater": "direct_electric",
    "direct electrical heater": "direct_electric",
    "heat pump": "heat_pump",
    "heat exchanger": "district_exchanger",
    "heat exchanger (incl. district)": "district_exchanger",
    "stove heating": "stove",
    "wood stove": "stove",
    "solar thermal installation": "solar_thermal",
    "others": "uninformative",
}
# Technology families compatible with each source-carrier family.
_COMPAT_VERSION = "equipment_compatibility_v1"
_SOURCE_COMPATIBLE_TECH: dict[str, set[str]] = {
    "gas": {"fuel_boiler", "stove", "uninformative"},
    "oil": {"fuel_boiler", "stove", "uninformative"},
    "biomass": {"fuel_boiler", "stove", "uninformative"},
    "other": {"fuel_boiler", "stove", "uninformative", "solar_thermal"},
    "district": {"district_exchanger", "uninformative"},
    "electricity": {"direct_electric", "fuel_boiler", "heat_pump",
                    "uninformative", "conversion_unknown"},
}
# "electricity" + fuel boiler is the named electric-boiler assumption, and
# electricity + uninformative system is conversion_unknown — both resolved
# by rules, not by the raw compatibility set.
_ELECTRIC_SPECIAL = {"fuel_boiler": "electric_boiler",
                     "uninformative": "conversion_unknown",
                     "conversion_unknown": "conversion_unknown"}


def _split_field(raw: Any) -> tuple[list[str], bool]:
    """Split a composite '/' field, normalizing tokens. Returns
    (tokens, had_empty_slot)."""
    if raw is None:
        return [], False
    parts = [_norm(p) for p in str(raw).split("/")]
    empty = any(p == "" for p in parts)
    return parts, empty


def _normalize_source(raw: Any) -> dict[str, Any]:
    """Normalize a primary-heating source label without consulting the
    system field — the order that keeps the old mapper's HP-from-system
    shortcut out of the decision path."""
    tokens, empty_slot = _split_field(raw)
    known = [(t, _SOURCE_TOKENS.get(t)) for t in tokens if t]
    unknown_tokens = [t for t in tokens if t and t not in _SOURCE_TOKENS]
    declared_no_heat = [t for t in tokens if t in _NO_HEAT_TOKENS]
    informative = [t for t in tokens
                   if t and t not in _SOURCE_UNKNOWN_TOKENS
                   and t not in _NO_HEAT_TOKENS]
    if not informative:
        kind = ("no_heat" if declared_no_heat else
                "unknown")
    elif len(tokens) > 1:
        kind = "composite"
    else:
        kind = "known"
    return {"kind": kind, "tokens": tokens, "mapped": known,
            "unmapped_tokens": unknown_tokens,
            "empty_slot": empty_slot,
            "declared_no_heat": bool(declared_no_heat),
            "informative": informative}


def _system_token_tech(token: str) -> str:
    """Technology family of ONE raw system token, keeping slot positions:
    empty/unknown/no-heat tokens are 'uninformative'; labels that parse
    but do not name a device family are 'uninterpretable'."""
    if not token or token in _SOURCE_UNKNOWN_TOKENS \
            or token in _NO_HEAT_TOKENS:
        return "uninformative"
    if token in _SYSTEM_TECH:
        return _SYSTEM_TECH[token]
    if "heat pump" in token:
        return "heat_pump"          # QB "air/water heat pump ..." aliases
    if token.startswith("heat exchanger"):
        return "district_exchanger"
    if "electrical heater" in token or "electric heater" in token:
        return "direct_electric"
    if "boiler" in token:
        return "fuel_boiler"
    if "stove" in token:
        return "stove"
    return "uninterpretable"


def _normalize_system(raw: Any) -> dict[str, Any]:
    """Normalize a heating-system label into a technology family."""
    tokens, empty_slot = _split_field(raw)
    informative = [t for t in tokens
                   if t and t not in _SOURCE_UNKNOWN_TOKENS
                   and t not in _NO_HEAT_TOKENS]
    if not informative:
        return {"kind": "unknown", "tech": "uninformative",
                "tokens": tokens, "unmapped": [],
                "declared_no_heat": any(t in _NO_HEAT_TOKENS
                                        for t in tokens),
                "empty_slot": empty_slot}
    if len(informative) > 1:
        return {"kind": "composite", "tech": "composite",
                "tokens": tokens, "unmapped": [],
                "declared_no_heat": False, "empty_slot": empty_slot}
    token = informative[0]
    tech = _system_token_tech(token)
    if tech == "uninterpretable":
        return {"kind": "uninterpretable", "tech": tech, "tokens": tokens,
                "unmapped": [token], "declared_no_heat": False,
                "empty_slot": empty_slot}
    return {"kind": "known", "tech": tech, "tokens": tokens,
            "unmapped": [], "declared_no_heat": False,
            "empty_slot": empty_slot}


def _carriers_to_json(components) -> tuple[list[dict], str, bool]:
    out = []
    for c in components:
        d = c.model_dump(mode="json")
        out.append(d)
    carrier = out[0]["carrier"] if out else "unknown"
    is_hp = any("heat_pump" in (c.get("provenance") or "") for c in out)
    return out, carrier, is_hp


def _unknown_equivalent(priors, *, provenance: str) -> dict:
    return _component("unknown", "unknown", _accounting(priors),
                      provenance=provenance)


def _positive_share_components(carriers):
    """Components that actually meter delivered heat — a declared zero
    share (or the missing default 1.0) contributes nothing."""
    out = []
    for c in carriers:
        if not isinstance(c, dict):
            continue
        share = c.get("share")
        try:
            share = 1.0 if share in (None, "") else float(share)
        except (TypeError, ValueError):
            share = 0.0
        if share > 0:
            out.append(c)
    return out


def _resolved_result(*, status, carrier, technology, is_hp, carriers,
                     ambient, conversion, evidence, flags,
                     declared_carrier=None, unavailable_reason=None):
    # Availability is decided jointly by EVERY positive-share component:
    # a composite whose second slot is 'other'/'unknown' is as
    # unaccountable as one whose first slot is — slot order and the
    # largest share can never flip the measured-final-energy claim.
    active = _positive_share_components(carriers)
    unaccounted = sorted({c.get("carrier") for c in active
                          if c.get("carrier") in ("unknown", "other")})
    available = (conversion == "resolved"
                 and not unaccounted
                 and status in ("resolved", "assumption_resolved",
                                "annotated_qb_proxy"))
    if not available and unavailable_reason is None:
        if unaccounted:
            # 'Other' is always an accounting-equivalent channel, never
            # metered final energy. Solar-labelled others get their own
            # boundary reason instead of being lumped with generic
            # 'Others/Others'.
            solar = any("solar" in (c.get("provenance") or "")
                        or "solar" in str(technology)
                        for c in active)
            if unaccounted == ["other"] and solar:
                unavailable_reason = (
                    "solar thermal delivered heat is unmetered; "
                    "accounting-equivalent boundary only")
            elif unaccounted == ["other"]:
                unavailable_reason = (
                    "carrier 'other' is an accounting equivalent, not "
                    "metered final energy")
            else:
                unavailable_reason = (
                    f"unmetered component carrier(s) "
                    f"{'+'.join(unaccounted)} in resolved equipment; "
                    "delivered-heat equivalent only")
        else:
            reasons = {"conversion_unknown":
                           "conversion unknown for declared carrier; "
                           "delivered-heat equivalent only",
                       "unresolved":
                           "equipment unresolved; delivered-heat "
                           "equivalent only"}
            unavailable_reason = reasons.get(conversion,
                                             "equipment unresolved")
    return {"status": status, "carrier": carrier,
            "declared_carrier": declared_carrier or carrier,
            "technology": technology, "is_heat_pump": is_hp,
            "ambient_source": ambient,
            "conversion_status": conversion,
            "final_energy_available": bool(available),
            "unavailable_reason": None if available else unavailable_reason,
            "carriers": carriers, "evidence": evidence,
            "quality_flags": flags,
            "included_in_equipped_experiment": True,
            "no_heat_generator": False}


def _composite_unresolved(provenance, flag, priors, evidence, flags):
    return _resolved_result(
        status="composite_unresolved", carrier="unknown",
        technology="composite", is_hp=False,
        carriers=[_unknown_equivalent(priors, provenance=provenance)],
        ambient="unspecified", conversion="unresolved",
        evidence=evidence, flags=flags + [flag])


def _slot_technology(carrier, src_tech, sys_tech):
    """Apply the compatibility rules to ONE source/system slot pair.

    Returns (component_technology, None, None) on success or
    (None, failure_kind, reason) where failure_kind is 'conflict' (a true
    technical contradiction like fuel + heat pump) or
    'conversion_unknown'/'unresolved' (insufficient evidence)."""
    if src_tech == "heat_pump":
        if sys_tech in ("heat_pump", "uninformative"):
            return "heat_pump", None, None
        return None, "conflict", f"heat_pump_source_vs_{sys_tech}"
    if carrier == "electricity":
        if sys_tech == "heat_pump":
            return "heat_pump", None, None
        if sys_tech == "direct_electric":
            return "direct_electric", None, None
        if sys_tech == "fuel_boiler":
            return "electric_boiler", None, None
        if sys_tech in ("uninformative", "uninterpretable", "composite"):
            return None, "conversion_unknown", \
                "electricity_declared_conversion_unknown"
        return None, "conflict", f"electricity_vs_{sys_tech}"
    allowed = _SOURCE_COMPATIBLE_TECH.get(carrier, set())
    if sys_tech in allowed:
        return (sys_tech if sys_tech != "uninformative"
                else src_tech or "fuel_conversion"), None, None
    return None, "conflict", f"{carrier}_vs_{sys_tech}"


def _composite_resolution(src, sysinfo, shares_raw, priors, evidence,
                          flags):
    """Resolve a composite source ONLY with explicit delivered-heat
    shares, aligning source, system and share arrays by ORIGINAL slot
    position — empty and unknown slots are preserved and never re-packed
    before matching.

    Shares must exist, align one-to-one with source slots, be finite,
    non-negative and sum to one within float tolerance. A single system
    token broadcasts to every slot; a composite system must align
    slot-by-slot. Any violation keeps the source unresolved — never
    equal-mix, drop slots, or assume all-heat-pump."""
    assumptions = _accounting(priors)
    slots = src["tokens"]  # original split: keeps empty/unknown positions
    if not slots or src["empty_slot"]:
        # An empty slot makes positional evidence unalignable: the share
        # attached to that position cannot be attributed to any carrier.
        return _composite_unresolved(
            "composite_source_empty_slot_thermal_only",
            "composite_source_empty_slot", priors, evidence, flags)
    if shares_raw is None:
        return _composite_unresolved(
            "composite_source_without_delivered_shares_thermal_only",
            "composite_source_without_delivered_shares",
            priors, evidence, flags)
    if isinstance(shares_raw, str):
        share_tokens = [t.strip() for t in shares_raw.split("/")]
    else:
        share_tokens = list(shares_raw)
    if len(share_tokens) != len(slots):
        return _composite_unresolved(
            "composite_shares_misaligned_thermal_only",
            f"composite_share_length_mismatch:"
            f"{len(share_tokens)}vs{len(slots)}", priors, evidence, flags)
    shares = []
    for t in share_tokens:
        try:
            s = float(t)
        except (TypeError, ValueError):
            return _composite_unresolved(
                "composite_share_nonnumeric_thermal_only",
                f"composite_share_nonnumeric:{t}", priors, evidence, flags)
        if not math.isfinite(s) or s < 0:
            return _composite_unresolved(
                "composite_share_invalid_thermal_only",
                f"composite_share_invalid:{t}", priors, evidence, flags)
        shares.append(s)
    if not math.isclose(sum(shares), 1.0, abs_tol=1e-6):
        return _composite_unresolved(
            "composite_shares_not_unit_thermal_only",
            "composite_shares_do_not_sum_to_one", priors, evidence, flags)
    # System slots: a single token (or an uninformative declaration)
    # broadcasts to every component; a composite system must align
    # one-to-one with the source slots.
    sys_tokens = sysinfo["tokens"]
    if len(sys_tokens) <= 1:
        sys_techs = [sysinfo["tech"]] * len(slots)
    elif len(sys_tokens) == len(slots):
        sys_techs = [_system_token_tech(t) for t in sys_tokens]
    else:
        return _composite_unresolved(
            "composite_system_source_misaligned_thermal_only",
            f"composite_system_source_slot_mismatch:"
            f"{len(sys_tokens)}vs{len(slots)}", priors, evidence, flags)
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    ambient = "unspecified"
    for token, share, sys_tech in zip(slots, shares, sys_techs):
        if not token or token in _SOURCE_UNKNOWN_TOKENS \
                or token in _NO_HEAT_TOKENS:
            # A declared share attached to an empty/unknown slot cannot be
            # attributed to any carrier — the whole mix stays unresolved.
            return _composite_unresolved(
                "composite_slot_unknown_carrier_thermal_only",
                f"composite_slot_unknown_carrier:{token or '<empty>'}",
                priors, evidence, flags)
        info = dict(src["mapped"]).get(token)
        if info is None:
            return _composite_unresolved(
                "composite_token_unmapped_thermal_only",
                f"composite_token_unmapped:{token}",
                priors, evidence, flags)
        if info["technology"] == "ambient":
            if sys_tech != "heat_pump":
                return _composite_unresolved(
                    "composite_ambient_without_technology_thermal_only",
                    "composite_ambient_label_needs_heat_pump_technology",
                    priors, evidence, flags)
            carrier, technology = "electricity", "heat_pump"
            ambient = info["ambient"]
        else:
            carrier = info["carrier"]
            technology, failure, reason = _slot_technology(
                carrier, info["technology"], sys_tech)
            if failure == "conflict":
                return _conflict(evidence, flags, priors,
                                 "composite:" + "+".join(slots),
                                 "composite system", reason)
            if failure:
                return _composite_unresolved(
                    f"composite_slot_{reason}_thermal_only",
                    f"composite_slot_{reason}:{token}",
                    priors, evidence, flags)
            if ambient == "unspecified":
                ambient = info.get("ambient") or "unspecified"
        comp = _component(carrier, technology, assumptions,
                          provenance="composite_explicit_delivered_share:"
                                     f"{technology}")
        comp["share"] = share
        key = (carrier, technology)
        if key in merged:
            # Same-class duplicate slots ('Gas/Gas'+'Boiler/Boiler')
            # merge into one component with the summed share.
            merged[key]["share"] += share
        else:
            merged[key] = comp
            order.append(key)
    components = [merged[k] for k in order]
    is_hp = any(k[1] == "heat_pump" for k in order)
    primary = None
    for k in order:
        share = merged[k]["share"]
        if share and (primary is None or share > primary[1]):
            primary = (k[0], share)
    return _resolved_result(
        status="resolved", carrier=primary[0] if primary else "unknown",
        technology="composite_explicit_shares", is_hp=is_hp,
        carriers=components, ambient=ambient,
        conversion="resolved", evidence=evidence,
        flags=flags + ["composite_source_explicit_delivered_shares"])


def _survey_pair_resolution(survey_source, survey_system, priors,
                            evidence, flags, delivered_shares=None):
    """Apply the v2 §6.3 decision table to one source/system pair.

    The pair is normalized field-by-field BEFORE any carrier component is
    built; compatibility between the declared source technology and the
    declared system technology decides resolved/conflict/conversion_unknown.
    """
    assumptions = _accounting(priors)
    src = _normalize_source(survey_source)
    sysinfo = _normalize_system(survey_system)

    ambient = "unspecified"
    src_tech = None
    carrier = None
    if src["kind"] == "known":
        token_map = dict(src["mapped"])
        info = token_map.get(src["informative"][0])
        if info is None:                       # informative but unmapped
            src["kind"] = "unmapped"
        elif info["technology"] == "ambient":  # ambient label alone
            src["kind"] = "ambient_only"
            ambient = info["ambient"]
        else:
            carrier = info["carrier"]
            src_tech = info["technology"]
            ambient = info.get("ambient") or "unspecified"
    elif src["kind"] == "composite":
        return _composite_resolution(src, sysinfo, delivered_shares,
                                     priors, evidence, flags)
    if src["kind"] == "ambient_only":
        # An ambient-source label alone cannot confirm equipment.
        return _unknown_or_fallback(
            src, sysinfo, priors, evidence, flags, ambient=ambient)
    if src["kind"] in ("unknown", "unmapped"):
        if src["kind"] == "unmapped":
            flags.append("survey_source_unmapped:"
                         + "|".join(src["informative"]))
        return _unknown_or_fallback(
            src, sysinfo, priors, evidence, flags, ambient=ambient)
    if src["kind"] == "no_heat":
        return None  # handled by caller

    # ---- source known: compatibility against the system ------------------
    sys_tech = sysinfo["tech"]
    hp_source = src_tech == "heat_pump"
    result_carrier = carrier
    if hp_source:
        if sys_tech in ("uninformative",):
            status, technology, is_hp = "resolved", "heat_pump", True
            flags.append("system_uninformative_source_primary")
        elif sys_tech == "heat_pump":
            status, technology, is_hp = "resolved", "heat_pump", True
        else:
            return _conflict(evidence, flags, priors,
                             survey_source, survey_system,
                             "heat_pump_source_vs_" + sys_tech)
    elif carrier == "electricity":
        if sys_tech == "heat_pump":
            status, technology, is_hp = "resolved", "heat_pump", True
        elif sys_tech == "direct_electric":
            status, technology, is_hp = "resolved", "direct_electric", False
        elif sys_tech == "fuel_boiler":
            status, technology, is_hp = ("assumption_resolved",
                                         "electric_boiler", False)
            flags.append("electric_boiler_from_survey_pair_assumption")
        elif sys_tech in ("uninformative", "uninterpretable",
                          "composite"):
            # Electricity declared but the conversion is undetermined —
            # keep the declared carrier, mark conversion_unknown, never
            # guess COP 1 or 3.
            flags.append("electricity_declared_conversion_unknown")
            return _resolved_result(
                status="resolved", carrier="electricity",
                technology="conversion_unknown", is_hp=False,
                carriers=[_unknown_equivalent(
                    priors, provenance="conversion_unknown_declared_"
                                       "electricity_thermal_only_"
                                       "equivalent")],
                ambient="unspecified", conversion="conversion_unknown",
                evidence=evidence, flags=flags,
                declared_carrier="electricity")
        else:  # stove / district exchanger cannot run on electricity
            return _conflict(evidence, flags, priors,
                             survey_source, survey_system,
                             "electricity_vs_" + sys_tech)
    else:  # fuel / district / other carrier families
        allowed = _SOURCE_COMPATIBLE_TECH.get(carrier, set())
        if sys_tech in allowed:
            status = "resolved"
            is_hp = False
            technology = (sys_tech if sys_tech != "uninformative"
                          else src_tech or "fuel_conversion")
            if sys_tech == "uninformative":
                flags.append("system_uninformative_source_primary")
        else:
            return _conflict(evidence, flags, priors,
                             survey_source, survey_system,
                             f"{carrier}_vs_{sys_tech}")
    comp = _component(result_carrier, technology, assumptions,
                      provenance="survey_primary_pair")
    return _resolved_result(
        status=status, carrier=result_carrier, technology=technology,
        is_hp=is_hp, carriers=[comp], ambient=ambient,
        conversion="resolved", evidence=evidence, flags=flags)


def _conflict(evidence, flags, priors, source, system, reason):
    return _resolved_result(
        status="conflict", carrier="unknown", technology="conflict",
        is_hp=False,
        carriers=[_unknown_equivalent(
            priors, provenance="conflicting_source_system_thermal_only")],
        ambient="unspecified", conversion="unresolved",
        evidence=evidence,
        flags=flags + ["survey_source_system_conflict",
                       f"conflict:{reason}",
                       f"evidence:{_norm(source)}+{_norm(system)}"])


def _unknown_or_fallback(src, sysinfo, priors, evidence, flags, *,
                         ambient):
    """Source missing/unmapped: discriminating system first, then the
    explicit opt-in QB annotated proxy (both survey fields unknown only)."""
    assumptions = _accounting(priors)
    sys_tech = sysinfo["tech"]
    if sys_tech == "heat_pump" and sysinfo["kind"] == "known":
        flags.append("electric_heatpump_from_system_assumption")
        comp = _component("electricity", "heat_pump", assumptions,
                          provenance="system_only_assumption")
        return _resolved_result(
            status="assumption_resolved", carrier="electricity",
            technology="heat_pump", is_hp=True, carriers=[comp],
            ambient=ambient, conversion="resolved",
            evidence=evidence, flags=flags)
    if sys_tech == "direct_electric" and sysinfo["kind"] == "known":
        comp = _component("electricity", "direct_electric", assumptions,
                          provenance="system_only_assumption")
        return _resolved_result(
            status="assumption_resolved", carrier="electricity",
            technology="direct_electric", is_hp=False, carriers=[comp],
            ambient=ambient, conversion="resolved",
            evidence=evidence,
            flags=flags + ["direct_electric_from_system_assumption"])
    if sys_tech == "district_exchanger" and sysinfo["kind"] == "known":
        comp = _component("district", "district_heat_exchanger",
                          assumptions,
                          provenance="system_only_assumption")
        return _resolved_result(
            status="assumption_resolved", carrier="district",
            technology="district_heat_exchanger", is_hp=False,
            carriers=[comp], ambient=ambient, conversion="resolved",
            evidence=evidence,
            flags=flags + ["district_from_system_assumption"])
    return None  # caller decides QB fallback / unknown


def _collapse_same_tokens(raw: Any) -> Any:
    """Collapse a composite field whose every non-empty slot repeats the
    same token ('Gas/Gas' -> 'Gas'). Empty slots or differing tokens keep
    the original string so slot alignment still applies."""
    if raw is None:
        return raw
    parts = [p.strip() for p in str(raw).split("/")]
    if len(parts) < 2:
        return raw
    if any(p == "" for p in parts):
        return raw
    if len({_norm(p) for p in parts}) == 1:
        return parts[0]
    return raw


def _qb_pair_resolution(qb_source, qb_system, priors, flags, *,
                        valid_match=True):
    """QB annotated-proxy rules (spec §6.3): HP system aliases, ambient
    source aliases, composite needs explicit shares (identical repeated
    tokens collapse first), No heat generator is never usable as
    equipment evidence."""
    assumptions = _accounting(priors)
    if not valid_match:
        return None, flags + ["qb_proxy_match_unresolved_not_usable"]
    qb_source = _collapse_same_tokens(qb_source)
    qb_system = _collapse_same_tokens(qb_system)
    src = _normalize_source(qb_source)
    sysinfo = _normalize_system(qb_system)
    if sysinfo["declared_no_heat"] or src["kind"] == "no_heat":
        return None, flags + ["qb_proxy_no_heat_generator_not_usable"]
    # QB HP systems: "heat pump for single/multiple buildings" and any
    # other label containing 'heat pump' — normalized already. Composite QB
    # equipment without explicit delivered-heat shares is reported as
    # composite_unresolved, never silently dropped to generic unknown.
    if sysinfo["kind"] == "composite":
        flags.append("qb_proxy_composite_system_unresolved")
        return _resolved_result(
            status="composite_unresolved", carrier="unknown",
            technology="composite", is_hp=False,
            carriers=[_unknown_equivalent(
                priors, provenance="qb_composite_without_delivered_"
                                   "shares_thermal_only")],
            ambient="unspecified", conversion="unresolved",
            evidence={}, flags=flags), flags
    ambient = "unspecified"
    if src["kind"] == "composite":
        return None, flags + ["qb_proxy_composite_source_needs_shares"]
    if src["kind"] in ("known", "ambient_only"):
        info = dict(src["mapped"]).get(src["informative"][0])
        if info and info["technology"] == "ambient":
            ambient = info["ambient"]
            src["kind"] = "ambient_only"
    if sysinfo["tech"] == "heat_pump" and sysinfo["kind"] == "known":
        if src["kind"] in ("unknown", "unmapped", "ambient_only"):
            # Spec §6.3 QB rule: HP system + missing/Not-determined or
            # ambient source (Air/Geothermal/...) -> electric heat pump
            # with the recorded ambient subclass. A *fuel* source paired
            # with an HP system is a discrepancy, not an HP.
            comp = _component("electricity", "heat_pump", assumptions,
                              provenance="qb_annotated_proxy_heat_pump")
            return {"status": "annotated_qb_proxy",
                    "carrier": "electricity", "technology": "heat_pump",
                    "is_heat_pump": True, "carriers": [comp],
                    "ambient_source": ambient}, flags
        # A known *electric* source + HP system is compatible evidence:
        # Electricity declares only the carrier, and the system supplies
        # the conversion (same rule as the survey decision table).
        if src["kind"] == "known":
            info = dict(src["mapped"]).get(src["informative"][0])
            if info and info["carrier"] == "electricity" \
                    and info["technology"] != "heat_pump":
                comp = _component(
                    "electricity", "heat_pump", assumptions,
                    provenance="qb_annotated_proxy_heat_pump")
                return {"status": "annotated_qb_proxy",
                        "carrier": "electricity",
                        "technology": "heat_pump",
                        "is_heat_pump": True, "carriers": [comp],
                        "ambient_source": ambient}, flags + [
                            "qb_electricity_source_heat_pump_system"]
            # Fuel/other source vs HP system remains a discrepancy, not
            # an HP; a declared heat-pump *source* resolves below.
            if info and info["technology"] != "heat_pump":
                return None, flags + [
                    "qb_proxy_hp_system_vs_known_source_discrepancy"]
        # fall through to the generic pair path for a declared HP source
    if src["kind"] == "known":
        # Known QB source: apply the same source/system compatibility
        # table as the survey path — an uninformative or absent system
        # keeps the declared carrier instead of discarding the evidence.
        pair = _survey_pair_resolution(qb_source, qb_system, priors,
                                       {}, list(flags))
        if pair is not None and pair.get("status") in (
                "resolved", "assumption_resolved") \
                and pair.get("conversion_status") == "resolved":
            pair["status"] = "annotated_qb_proxy"
            return pair, flags + pair["quality_flags"][len(flags):]
        return None, flags + ["qb_proxy_pair_not_resolvable:" +
                              str(None if pair is None else
                                  pair.get("conversion_status"))]
    return None, flags + ["qb_proxy_not_usable"]


def _match_is_valid(matched_row: Mapping[str, Any]) -> bool:
    """QB fallback requires a *valid* repaired match. An explicit
    ``match_status`` starting with 'unresolved' (or a missing selected
    EGID when the field exists) disqualifies the proxy."""
    status = _norm((matched_row or {}).get("match_status")
                   or (matched_row or {}).get("status"))
    if status.startswith("unresolved"):
        return False
    return True


def resolve_equipment(survey_row: Mapping[str, Any],
                      matched_row: Mapping[str, Any],
                      *, recipe: str, priors,
                      qb_equipment_fallback: bool = False,
                      strict_final_energy: bool = False,
                      valid_match: bool | None = None) -> dict[str, Any]:
    """Resolve one household's primary space-heating equipment.

    ``strict_final_energy`` (opt-in) refuses unresolved/conflict/
    conversion-unknown outcomes instead of returning the
    thermal-only equivalent. ``valid_match`` overrides the match-status
    inference for the QB annotated proxy."""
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
        "compatibility_table": _COMPAT_VERSION,
    }
    flags: list[str] = []

    if recipe == "legacy_qb_first_v1":
        # Reproduce thermal_record() carrier values byte-for-byte: same
        # QB-first label selection, same declared conversion provenance.
        from ..parameters.thermal.mapping import household_params_from_row
        hid = str(matched_row.get("household_id") or "")
        hp = household_params_from_row(
            matched_row, household_id=hid, hp_cop=priors.heat_pump_cop,
            legacy_compat=True)
        carriers = []
        is_hp = False
        for component in hp.carriers:
            c = component.model_dump(mode="json")
            if c["carrier"] == "electricity":
                is_hp = "heat_pump" in (component.provenance or "")
                c["cop"] = (priors.heat_pump_cop if is_hp
                            else priors.direct_electric_cop)
                c["provenance"] = (f"{component.provenance};{priors.version}"
                                   f":declared_constant_COP={c['cop']}")
            else:
                c["efficiency"] = getattr(
                    priors, f"{c['carrier']}_efficiency",
                    priors.other_efficiency)
                c["provenance"] = (
                    f"{component.provenance};{priors.version}"
                    f":declared_conversion_efficiency={c['efficiency']}")
                if c["carrier"] in {"unknown", "other"}:
                    c["provenance"] += (";accounting_equivalent_only"
                                        "_not_measured_final_energy")
            carriers.append(c)
        carrier = carriers[0]["carrier"] if carriers else "unknown"
        return {"recipe": recipe, "status": "resolved",
                "carrier": carrier, "is_heat_pump": is_hp,
                "technology": ("heat_pump" if is_hp else carrier),
                "ambient_source": "unspecified",
                "conversion_status": "resolved",
                "declared_carrier": carrier,
                "final_energy_available": carrier not in ("unknown",),
                "unavailable_reason": None,
                "carriers": carriers, "evidence": evidence,
                "quality_flags": ["legacy_qb_first_ordering"],
                "included_in_equipped_experiment":
                    "no heat generator" not in _norm(qb_system or survey_system),
                "no_heat_generator":
                    "no heat generator" in _norm(qb_system or survey_system)}

    # ---- survey_primary_v1 -------------------------------------------------
    src = _normalize_source(survey_source)
    sysinfo = _normalize_system(survey_system)
    if src["kind"] == "no_heat" or sysinfo["declared_no_heat"]:
        return {"recipe": recipe, "status": "no_heat_generator",
                "carrier": "unknown", "declared_carrier": "unknown",
                "is_heat_pump": False, "technology": "none",
                "ambient_source": "unspecified",
                "conversion_status": "unresolved",
                "final_energy_available": False,
                "unavailable_reason": "explicit no-heating declaration",
                "carriers": [], "evidence": evidence,
                "quality_flags": ["explicit_no_heating_device"],
                "included_in_equipped_experiment": False,
                "no_heat_generator": True}

    res = _survey_pair_resolution(
        survey_source, survey_system, priors, evidence, flags,
        delivered_shares=(survey_row or {}).get(
            "space_heating_delivered_heat_shares"))
    if res is None:
        # Both survey fields unknown: explicit opt-in QB annotated proxy.
        both_survey_unknown = (src["kind"] == "unknown"
                               and sysinfo["kind"] == "unknown")
        match_ok = (_match_is_valid(matched_row) if valid_match is None
                    else bool(valid_match))
        if qb_equipment_fallback and both_survey_unknown and match_ok:
            qb_res, flags = _qb_pair_resolution(
                qb_source, qb_system, priors, flags,
                valid_match=match_ok)
            if qb_res is not None:
                flags.append("proxy_equipment_fallback")
                qb_status = qb_res.get("status", "annotated_qb_proxy")
                res = _resolved_result(
                    status=qb_status,
                    carrier=qb_res["carrier"],
                    technology=qb_res["technology"],
                    is_hp=qb_res["is_heat_pump"],
                    carriers=qb_res["carriers"],
                    ambient=qb_res.get("ambient_source", "unspecified"),
                    conversion=("resolved" if qb_status == "annotated_qb_proxy"
                                else qb_res.get("conversion_status",
                                               "unresolved")),
                    evidence=evidence, flags=flags,
                    unavailable_reason=qb_res.get("unavailable_reason"))
        else:
            if not both_survey_unknown:
                flags.append("qb_fallback_not_permitted_"
                             "survey_field_known")
            elif not qb_equipment_fallback:
                flags.append("qb_fallback_disabled")
            elif not match_ok:
                flags.append("qb_fallback_match_invalid")
        if res is None:
            res = _resolved_result(
                status="unknown", carrier="unknown", technology="unknown",
                is_hp=False,
                carriers=[_unknown_equivalent(
                    priors, provenance="thermal_only_unknown")],
                ambient="unspecified", conversion="unresolved",
                evidence=evidence, flags=flags)
    if strict_final_energy and not res["final_energy_available"]:
        hid = (matched_row or {}).get("household_id") \
            or (survey_row or {}).get("household_id") or "?"
        raise ValueError(
            f"strict_final_energy: household {hid} equipment is "
            f"{res['status']}/{res['conversion_status']} "
            f"({res['unavailable_reason']}); final energy unavailable")
    if _norm(ownership) == "yes" and not res["is_heat_pump"]:
        res["quality_flags"].append("heat_pump_ownership_but_not_primary")
    if _norm(ownership) == "no" and res["is_heat_pump"]:
        res["quality_flags"].append("primary_heat_pump_ownership_denied")
    dhw_norm = _norm(dhw_source)
    if "heat pump" in dhw_norm and not res["is_heat_pump"]:
        res["quality_flags"].append("dhw_heat_pump_not_space_heating")
    res["recipe"] = recipe
    return res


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
    if equipment_scenario == "counterfactual_heat_pump_retrofit":
        # Explicit supported override: a declared retrofit installs an
        # electric heat pump — this is the ONLY scenario under which an
        # observed 'no heat generator' household may enter a heating
        # study (enforced in build_run_config).
        return [_component("electricity", "heat_pump", assumptions,
                           provenance="counterfactual_retrofit_"
                                      "heat_pump_installed")]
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


def final_energy_available(resolution: Mapping[str, Any],
                           equipment_scenario: str) -> tuple[bool, str | None]:
    """Whether known final-energy totals may include this household.

    Counterfactual accounting scenarios carry their own declared
    conversion and are always computable; ``observed`` follows the
    resolved conversion status."""
    if equipment_scenario != "observed":
        return True, None
    if resolution.get("final_energy_available"):
        return True, None
    return False, resolution.get("unavailable_reason") or \
        "equipment unresolved"


def freeze_equipment_profile(
        *, recipe: str, household_ids: Sequence[str],
        matched_by_hid: Mapping[str, Mapping[str, Any]],
        survey_by_hid: Mapping[str, Mapping[str, Any]], priors,
        qb_equipment_fallback: bool = False,
        valid_match_ids: set | None = None,
        unresolved_match_ids: set | None = None,
        strict_final_energy: bool = False) -> dict:
    """Freeze the equipment identification for one matrix.

    ``valid_match_ids``/``unresolved_match_ids`` mark which households have
    a verified repaired building match (QB fallback precondition).
    ``strict_final_energy`` refuses to freeze when any selected household
    lacks a computable final-energy conversion (opt-in; default keeps the
    thermal-only unknown strategy)."""
    from collections import Counter
    if recipe not in EQUIPMENT_RECIPES:
        raise ValueError(f"unknown equipment_recipe {recipe!r}")
    households: dict[str, Any] = {}
    status_counts: Counter = Counter()
    carrier_counts: Counter = Counter()
    unavailable: list[str] = []
    for hid in map(str, household_ids):
        if valid_match_ids is not None:
            valid = hid in {str(x) for x in valid_match_ids}
        elif unresolved_match_ids is not None:
            valid = hid not in {str(x) for x in unresolved_match_ids}
        else:
            valid = None
        res = resolve_equipment(survey_by_hid.get(hid) or {},
                                matched_by_hid[hid], recipe=recipe,
                                priors=priors,
                                qb_equipment_fallback=qb_equipment_fallback,
                                valid_match=valid)
        res["household_id"] = hid
        status_counts[res["status"]] += 1
        carrier_counts[res["carrier"]] += 1
        households[hid] = res
        if not res.get("final_energy_available"):
            unavailable.append(hid)
    if strict_final_energy and unavailable:
        details = {h: {"status": households[h]["status"],
                       "conversion_status": households[h].get(
                           "conversion_status"),
                       "reason": households[h].get("unavailable_reason")}
                   for h in unavailable}
        raise ValueError(
            "strict_final_energy: unresolved equipment in the selected "
            f"cohort; refusing prepare: {json.dumps(details, indent=2)}")
    return {
        "schema": PROFILE_SCHEMA,
        "equipment_recipe": recipe,
        "unknown_strategy": UNKNOWN_STRATEGY,
        "strict_final_energy": bool(strict_final_energy),
        "qb_equipment_fallback": bool(qb_equipment_fallback),
        "equipment_scenarios_supported": list(EQUIPMENT_SCENARIOS),
        "accounting_assumptions": {
            k: dict(v) for k, v in _accounting(priors).items()},
        "engineering_priors_version": priors.version,
        "households": households,
        "counts": {"status": dict(status_counts),
                   "carrier": dict(carrier_counts)},
        "final_energy_coverage": {
            "households_total": len(households),
            "final_energy_available": len(households) - len(unavailable),
            "final_energy_unavailable": list(unavailable),
            "coverage_share": (len(households) - len(unavailable))
                              / len(households) if households else None},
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
                    unresolved_match_ids: set | None = None,
                    output_csv: str | Path | None = None,
                    ) -> dict[str, Any]:
    """Full-candidate audit (all rows incl. rejected), counts per status."""
    from collections import Counter
    records = []
    status_counts: Counter = Counter()
    carrier_counts: Counter = Counter()
    included = 0
    for hid in sorted(matched_by_hid, key=lambda x: int(x)):
        valid = None if unresolved_match_ids is None else \
            hid not in {str(x) for x in unresolved_match_ids}
        res = resolve_equipment(survey_by_hid.get(hid) or {},
                                matched_by_hid[hid], recipe=recipe,
                                priors=priors,
                                qb_equipment_fallback=qb_equipment_fallback,
                                valid_match=valid)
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
