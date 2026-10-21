"""Heterogeneous 1R1C thermal capacity recipes (v2 handoff, group A).

Keeps the existing 1R1C model. ``legacy`` reproduces the historical
QBuildings-specific-capacity mapping numerically; ``geak2009``/``geak2016``
draw ONE construction-mass class per canonical physical building from the
published GEAK (Pongelli et al. 2023) count priors and attach a SIA
standard specific capacity to the drawn class.

Sampling rules (frozen contract):

* the draw is per *building*, not per household: all households assigned to
  the same canonical selected proxy share the mass class and the specific
  capacity, while total C scales by each dwelling's own area;
* the latent uniform ``u`` is a keyed hash of
  ``table|seed|realization|building`` — it does NOT include the recipe, so
  geak2009/geak2016 sensitivity uses identical classes (common random
  numbers), and it never consumes behaviour/hazard RNG;
* the class is the first cumulative probability strictly greater than u,
  over the fixed order heavy, medium, light, very_light.

GEAK counts are authoritative; published probabilities are consistency
checks only.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

MASS_CLASSES = ("heavy", "medium", "light", "very_light")

# SIA 380/1 specific capacity values per mass class, J/(m2 ERA K).
# 2009 column keeps the *paper* values (500/300/100/50 kJ), not the rounded
# Wh display values. 2016 uses the revised standard (540/288/108/36 kJ).
CAPACITY_TABLES: dict[str, dict[str, float]] = {
    "sia380_1_2009_paper": {
        "heavy": 500000.0, "medium": 300000.0,
        "light": 100000.0, "very_light": 50000.0},
    "sia380_1_2016": {
        "heavy": 540000.0, "medium": 288000.0,
        "light": 108000.0, "very_light": 36000.0},
}
CAPACITY_UNITS = "J/(m2 ERA K)"

GEAK_TABLE_ID = "geak_mass_class_v1"
GEAK_PRIORS_CSV_SHA256 = (
    "8ecaa6f2ade0805c043d629f6536372c2e29c3fcd70f26b0b9598b4419dbb665")
GEAK_SUPPLEMENT_ZIP_SHA256 = (
    "3dbd98ed6d7a96a5b9cbb94de039f242e8baada37f07fc8c0ec0be7de7f969c3")
GEAK_SOURCE = {
    "citation": "Pongelli et al., Buildings 2023, 13, 40; supplementary "
                "workbooks S1-S9, mass-class counts (rows 22-23 per sheet)",
    "article": "https://www.mdpi.com/2075-5309/13/1/40",
    "supplement": "https://mdpi-res.com/d_attachment/buildings/buildings-13-00040/article_deploy/buildings-13-00040-s001.zip",
    "prior_csv_sha256": GEAK_PRIORS_CSV_SHA256,
    "supplement_zip_sha256": GEAK_SUPPLEMENT_ZIP_SHA256,
    "note": "certificate-derived statistical prior, not observed construction; "
            "counts authoritative, probabilities are consistency checks",
    "retrieved": "2026-10-17",
    "area_basis": "ERA (energy reference area) per GEAK/SIA 380/1",
    "public_prior_csv": "data/reference/thermal/Pongelli_2023_construction_priors.csv",
    "source_manifest": "data/reference/thermal/GEAK_PRIORS_MANIFEST.json",
}

# (building_type, construction_period) -> (n, heavy, medium, light, very_light)
# Counts, extracted from the public supplement; 18 strata, 46,580 records.
GEAK_MASS_CLASS_COUNTS: dict[tuple[str, str], tuple[int, int, int, int, int]] = {
    ("MFH", "Before 1919"): (2605, 1691, 819, 93, 2),
    ("MFH", "1919-1945"): (1554, 937, 579, 37, 1),
    ("MFH", "1946-1960"): (2164, 1402, 735, 26, 1),
    ("MFH", "1961-1970"): (3040, 2175, 843, 22, 0),
    ("MFH", "1971-1980"): (3175, 2273, 873, 26, 3),
    ("MFH", "1981-1990"): (2613, 1671, 925, 17, 0),
    ("MFH", "1991-2000"): (1447, 960, 475, 10, 2),
    ("MFH", "2001-2010"): (1359, 973, 371, 15, 0),
    ("MFH", "2011-2019"): (2271, 1550, 679, 42, 0),
    ("SFH", "Before 1919"): (2884, 1291, 1251, 335, 7),
    ("SFH", "1919-1945"): (2568, 1148, 1205, 211, 4),
    ("SFH", "1946-1960"): (3359, 1465, 1597, 292, 5),
    ("SFH", "1961-1970"): (3334, 1605, 1512, 207, 10),
    ("SFH", "1971-1980"): (4344, 2037, 2069, 223, 15),
    ("SFH", "1981-1990"): (4259, 1964, 2107, 183, 5),
    ("SFH", "1991-2000"): (2204, 1050, 1022, 128, 4),
    ("SFH", "2001-2010"): (1536, 773, 628, 135, 0),
    ("SFH", "2011-2019"): (1864, 881, 790, 189, 4),
}
GEAK_TOTAL_RECORDS = 46580

THERMAL_RECIPES = {
    "legacy": None,
    "geak2009": "sia380_1_2009_paper",
    "geak2016": "sia380_1_2016",
}
DRAW_ALGORITHM = "sha256_u64_inverse_cdf_v1"
DRAW_CHANNEL = "geak_mass_class_v1"
PROFILE_SCHEMA = "thermal_profile_v1"

# QBuildings construction-period tokens -> GEAK table period.
_PERIOD_DIRECT = {
    "<1919": "Before 1919",
    "1919-1945": "1919-1945",
    "1946-1960": "1946-1960",
    "1961-1970": "1961-1970",
    "1971-1980": "1971-1980",
    "1981-1990": "1981-1990",
    "1991-2000": "1991-2000",
    "2001-2005": "2001-2010",
    "2006-2010": "2001-2010",
    "2001-2010": "2001-2010",
}
# SIA use class -> GEAK building type.
_USE_TO_TYPE = {"I": "MFH", "II": "SFH"}


def geak_priors() -> dict[tuple[str, str], dict[str, Any]]:
    """Validated prior table; raises on any internal inconsistency."""
    table: dict[tuple[str, str], dict[str, Any]] = {}
    total = 0
    for key, counts in GEAK_MASS_CLASS_COUNTS.items():
        n, heavy, medium, light, very_light = counts
        if min(counts) < 0 or any(not isinstance(c, int) for c in counts):
            raise ValueError(f"GEAK table defect: negative/non-int count {key}")
        if heavy + medium + light + very_light != n or n <= 0:
            raise ValueError(f"GEAK table defect: class counts != n for {key}")
        table[key] = {
            "n": n,
            "counts": dict(zip(MASS_CLASSES, (heavy, medium, light, very_light))),
            "probabilities": dict(zip(
                MASS_CLASSES,
                (heavy / n, medium / n, light / n, very_light / n)))}
        total += n
    if len(table) != 18 or total != GEAK_TOTAL_RECORDS:
        raise ValueError("GEAK table coverage changed (18 strata / 46,580)")
    return table


def verify_geak_priors_csv(path: str | Path) -> dict[str, Any]:
    """Cross-check an external prior CSV against the embedded count table."""
    import csv as _csv
    path = Path(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != GEAK_PRIORS_CSV_SHA256:
        raise ValueError(f"GEAK prior csv hash changed: {path}")
    rows = list(_csv.DictReader(path.open(newline="", encoding="utf-8")))
    embedded = geak_priors()
    if len(rows) != len(embedded):
        raise ValueError("GEAK csv row count differs from embedded table")
    for row in rows:
        key = (row["building_type"], row["construction_period"])
        cell = embedded.get(key)
        if cell is None:
            raise ValueError(f"GEAK csv unknown stratum {key}")
        if int(row["n"]) != cell["n"]:
            raise ValueError(f"GEAK csv n differs for {key}")
        for i, cls in enumerate(MASS_CLASSES):
            if int(row[f"{cls}_n"]) != cell["counts"][cls]:
                raise ValueError(f"GEAK csv count differs for {key}:{cls}")
            if abs(float(row[f"{cls}_p"]) - cell["probabilities"][cls]) > 1e-9:
                raise ValueError(f"GEAK csv probability differs for {key}:{cls}")
    return {"path": str(path), "sha256": digest, "strata": len(rows)}


def normalize_period(token: str) -> tuple[str, list[str]]:
    """Map one raw QBuildings period token to a GEAK table period."""
    raw = str(token).strip()
    if raw == ">2010":
        return "2011-2019", ["latest_period_proxy:>2010->2011-2019"]
    if raw in _PERIOD_DIRECT:
        return _PERIOD_DIRECT[raw], []
    raise ValueError(f"unmapped construction period token: {raw!r}")


def canonical_building_id(selected_egid: str) -> str:
    """Aggregate EGIDs (``a/b``) normalize to a sorted stable identity."""
    parts = [p.strip() for p in str(selected_egid).split("/") if p.strip()]
    if not parts:
        raise ValueError("empty building id")
    return "/".join(sorted(parts))


def _split_slots(value: Any, field: str) -> list[str]:
    """Split a slash-joined component field, preserving (and rejecting)
    empty slots like ``I//II`` or ``.5//.5`` instead of silently dropping
    them and corrupting positional alignment."""
    if value is None or str(value).strip() == "":
        return []
    parts = [p.strip() for p in str(value).split("/")]
    if any(p == "" for p in parts):
        raise ValueError(
            f"{field} contains an empty component slot: {value!r}")
    return parts


def building_components(record: Mapping[str, Any],
                        row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decompose a selected proxy into aligned (use, ratio, period) parts.

    ``record`` is the verified assignment record (selected_id_class /
    selected_use_ratio); ``row`` is the matched household row carrying the
    raw ``qb_period`` (possibly composite, aligned to the class ratio list).

    Spec §4.5: a single period on a multi-class row is broadcast to every
    component and flagged; multiple period tokens must align one-to-one
    with components — an ambiguous multi-period row fails loudly, never
    equal-mixes or first-item-picks. Ratios must be finite, non-negative,
    aligned with classes and sum to one within float tolerance; a zero
    share is a valid component that carries no probability mass. Empty
    slots in any array are a localizable input error.
    """
    flags: list[str] = []
    id_class = record.get("selected_id_class")
    use_ratio = record.get("selected_use_ratio")
    period_raw = str(row.get("qb_period") or "").strip()
    if not id_class:
        raise ValueError("building record lacks selected_id_class")
    classes = _split_slots(id_class, "id_class")
    ratios = _split_slots(use_ratio, "use_ratio")
    periods = _split_slots(period_raw, "period_construction")
    if len(classes) != len(ratios):
        raise ValueError(
            f"use class/ratio misalignment: {id_class!r} vs {use_ratio!r}")
    if not classes:
        raise ValueError("matched row has no residential use component")
    if not ratios:
        raise ValueError(f"missing use_ratio for classes {id_class!r}")
    shares: list[float] = []
    for token in ratios:
        try:
            s = float(token)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"use_ratio share is not a number: {token!r}") from exc
        if not math.isfinite(s) or s < 0:
            raise ValueError(f"invalid use_ratio share {token!r}")
        shares.append(s)
    total = math.fsum(shares)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"use ratios sum to {total}, expected 1.0")
    shares = [s / total for s in shares]
    if len(periods) == 1 and len(classes) > 1:
        flags.append("common_period_broadcast_to_components")
        periods = periods * len(classes)
    if len(periods) != len(classes):
        if len(periods) > 1:
            raise ValueError(
                f"ambiguous construction periods: {len(periods)} tokens "
                f"cannot align one-to-one with {len(classes)} components "
                f"({period_raw!r} vs {id_class!r}); refusing to guess "
                "the component<->period allocation")
        raise ValueError(
            f"period/component misalignment: {period_raw!r} vs {id_class!r}")
    components = []
    for cls, share, raw_period in zip(classes, shares, periods):
        btype = _USE_TO_TYPE.get(cls)
        if btype is None:
            raise ValueError(f"non-residential use class {cls!r} in proxy")
        mapped, pflags = normalize_period(raw_period)
        components.append({
            "use_class": cls, "building_type": btype,
            "ratio": share,
            "period_raw": raw_period, "period_mapped": mapped,
            "h_signature_kW_m2K": QB_ERA_H_SIGNATURE_KW_M2_K.get(raw_period),
            "flags": pflags + flags})
    return components


def components_signature(components: Sequence[Mapping[str, Any]]) -> str:
    """Stable signature of one building's components — used to detect
    conflicting source metadata between households sharing a canonical
    building before any first-row-wins selection."""
    payload = [{"use_class": c["use_class"],
                "building_type": c["building_type"],
                "ratio": c["ratio"],
                "period_raw": c["period_raw"],
                "period_mapped": c["period_mapped"]}
               for c in components]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _raw_source_signature(row_evidence: Mapping[str, Any]) -> dict:
    """Raw building-level physical evidence that must agree across all
    households sharing a canonical building. Numeric-looking values are
    compared as floats so '2.0' and '2.00' agree; per-dwelling fields
    (survey floor area, UA_W_K) are deliberately absent."""
    sig = {}
    for key in ("qb_egid", "qb_period", "qb_area_era_m2",
                "qb_thermal_transmittance_signature_kW_m2_K"):
        value = row_evidence.get(key)
        try:
            # Quantize at 1e-12: '0.00181' and '0.0018100000000000002'
            # are the same physical figure spelled by different CSV
            # writers — a genuinely different source value differs by
            # far more than this.
            value = round(float(value), 12)
        except (TypeError, ValueError):
            pass
        sig[key] = value
    return sig


# Raw H signature assigned to the newest construction class by the GEAK
# prior table (0.83 W/(m2 K) in kW units). Rows carrying exactly this
# value received the modern-class default rather than a measured older
# signature — the H parameter is period-extrapolated even when the
# component period itself was not.
GEAK_MODERN_H_SIGNATURE_KW_M2_K = 0.00083

# Canonical QB transmittance signature per raw construction-period token
# (kW/(m2 K)). The aggregate row signature is a use-ratio-weighted mix of
# these per-component values, so a modern-default component is diluted
# below 0.00083 whenever it shares the building with older-era mass —
# it must be detected at component level, not by comparing the mix.
QB_ERA_H_SIGNATURE_KW_M2_K = {
    "<1919": 0.00181,
    "1919-1945": 0.00202,
    "1946-1960": 0.00202,
    "1961-1970": 0.00202,
    "1971-1980": 0.00209,
    "1981-1990": 0.00152,
    "1991-2000": 0.00152,
    "2001-2005": 0.00152,
    "2006-2010": GEAK_MODERN_H_SIGNATURE_KW_M2_K,
    ">2010": GEAK_MODERN_H_SIGNATURE_KW_M2_K,
}


def mass_class_distribution(components: Sequence[Mapping[str, Any]],
                            priors: Mapping[tuple[str, str], Any]
                            ) -> dict[str, float]:
    """Mixture p(class|proxy) = sum_i r_i * p(class|type_i, period_i)."""
    merged: dict[tuple[str, str], float] = {}
    for comp in components:
        key = (str(comp["building_type"]), str(comp["period_mapped"]))
        merged[key] = merged.get(key, 0.0) + float(comp["ratio"])
    probs = {cls: 0.0 for cls in MASS_CLASSES}
    for (btype, period), share in merged.items():
        cell = priors.get((btype, period))
        if cell is None:
            raise ValueError(f"no GEAK prior for ({btype}, {period})")
        for cls in MASS_CLASSES:
            probs[cls] += share * cell["probabilities"][cls]
    return probs


def draw_u64(key_material: str) -> float:
    """Deterministic uniform in [0,1) from key material (first 8 hash bytes)."""
    digest = hashlib.sha256(key_material.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def inverse_cdf(probs: Mapping[str, float], u: float) -> str:
    """First cumulative probability strictly greater than u."""
    cumulative = 0.0
    for cls in MASS_CLASSES:
        cumulative += probs[cls]
        if u < cumulative:
            return cls
    # u is in [0,1) and the table sums to 1; only roundoff can reach here.
    return MASS_CLASSES[-1]


def draw_mass_class(probs: Mapping[str, float], *, thermal_seed: int,
                    realization_id: str, canonical_building: str
                    ) -> tuple[float, str]:
    """One deterministic building-level draw; recipe-free key material."""
    key = (f"{DRAW_CHANNEL}|seed={thermal_seed}|realization={realization_id}"
           f"|building={canonical_building}")
    u = draw_u64(key)
    return u, inverse_cdf(probs, u)


def specific_capacity(mass_class: str, recipe: str) -> float:
    table_name = THERMAL_RECIPES[recipe]
    if table_name is None:
        raise ValueError(f"recipe {recipe} has no standard capacity table")
    return CAPACITY_TABLES[table_name][mass_class]


def freeze_thermal_profile(
        *, recipe: str, thermal_seed: int, realization_id: str,
        household_ids: Sequence[str],
        thermal_by_hid: Mapping[str, Mapping[str, Any]],
        building_context: Mapping[str, Mapping[str, Any]]) -> dict:
    """Freeze one thermal realization for a matrix.

    ``thermal_by_hid`` supplies the strict mapper output per household
    (area, UA, capacity, building_id — H/P never change with the recipe).
    ``building_context`` supplies per-canonical-building components for the
    GEAK recipes; for ``legacy`` it may be empty.
    """
    if recipe not in THERMAL_RECIPES:
        raise ValueError(f"unknown thermal_recipe {recipe!r}")
    profile: dict[str, Any] = {
        "schema": PROFILE_SCHEMA,
        "thermal_recipe": recipe,
        "thermal_realization_id": realization_id,
        "thermal_seed": int(thermal_seed),
        "draw": {"algorithm": DRAW_ALGORITHM, "channel": DRAW_CHANNEL,
                 "class_order": list(MASS_CLASSES)},
        "area_basis": ("survey_floor_area_m2 (dwelling); qb_area_era_m2 "
                       "retained as whole-building sanity/provenance only"),
        "area_strategy": {
            "id": "existing_area_as_era_proxy_v1",
            "note": "survey-declared dwelling floor area is used as the "
                    "ERA proxy when scaling c and H to the dwelling; the "
                    "whole-building QB ERA is provenance only"},
        "net_usable_area_m2": None,
        "net_to_era_conversion": "not_implemented_this_round",
        "rng_separation": "thermal property stream keyed by "
                          "thermal_seed/realization/building; behaviour and "
                          "hazard RNG untouched",
        "buildings": {}, "households": {},
    }
    if recipe != "legacy":
        table_name = THERMAL_RECIPES[recipe]
        profile["capacity_table"] = {
            "table_id": table_name,
            "units": CAPACITY_UNITS,
            "values_J_m2_K": dict(CAPACITY_TABLES[table_name]),
            "geak_prior_table_id": GEAK_TABLE_ID,
            "geak_prior_csv_sha256": GEAK_PRIORS_CSV_SHA256,
            "geak_source": GEAK_SOURCE,
            "geak_count_table": {
                f"{bt}|{period}": {"n": n, "counts": dict(zip(
                    MASS_CLASSES, counts))}
                for (bt, period), (n, *counts) in
                GEAK_MASS_CLASS_COUNTS.items()},
        }
        priors = geak_priors()
        # Spec §8: households sharing a canonical building must carry
        # identical source metadata (use class, ratios, periods) AND
        # identical raw building-level physical evidence (raw H signature,
        # source ERA, declared period, selected EGID). Detect conflicts
        # BEFORE any first-row-wins selection and list every involved
        # household/building identifier. Ordinary household floor-area
        # scaling (survey_floor_area_m2, UA_W_K) is per-dwelling and never
        # participates in this comparison.
        canonical_members: dict[str, dict[str, Any]] = {}
        for hid in household_ids:
            ctx = building_context.get(hid)
            if ctx is None:
                raise ValueError(f"{hid}: no building context for GEAK recipe")
            if ctx.get("rejected"):
                raise ValueError(
                    f"{hid}: thermal inputs rejected — "
                    f"{ctx.get('rejection_reason')}")
            canonical = ctx["canonical_building_id"]
            sig = (components_signature(ctx["components"]),
                   _raw_source_signature(ctx.get("row_evidence") or {}))
            member = canonical_members.setdefault(
                canonical, {"signature": sig, "households": []})
            member["households"].append(hid)
            if member["signature"] != sig:
                raise ValueError(
                    f"conflicting source metadata for canonical building "
                    f"{canonical}: households {member['households']} supply "
                    "different use/ratio/period components or raw "
                    "building-level evidence (H signature / source ERA / "
                    "declared period); refusing to let the first row win")
        buildings: dict[str, Any] = {}
        for hid in household_ids:
            ctx = building_context.get(hid)
            canonical = ctx["canonical_building_id"]
            if canonical not in buildings:
                components = ctx["components"]
                probs = mass_class_distribution(components, priors)
                u, cls = draw_mass_class(
                    probs, thermal_seed=thermal_seed,
                    realization_id=realization_id,
                    canonical_building=canonical)
                buildings[canonical] = {
                    "canonical_building_id": canonical,
                    "components": components,
                    "probabilities": probs,
                    "draw_u": u, "mass_class": cls,
                    "specific_capacity_J_m2_K": specific_capacity(cls, recipe),
                    "quality_flags": sorted({f for c in components
                                             for f in c["flags"]}),
                    "shared_household_ids": list(
                        canonical_members[canonical]["households"]),
                    "source_record": ctx.get("source_record"),
                    "match_origin": ctx.get("match_origin"),
                }
        profile["buildings"] = buildings
    households: dict[str, Any] = {}
    for hid in household_ids:
        rec = dict(thermal_by_hid[hid])
        entry = {
            "household_id": hid,
            "building_id": rec["building_id"],
            "area_m2": rec["area_m2"],
            "area_basis": "survey_floor_area_m2",
            "C_J_K": rec["C_J_K"],
            "UA_W_K": rec["UA_W_K"],
            "heating_capacity_W": rec["heating_capacity_W"],
            "sources": {
                "UA_W_K": {
                    "field": "qb_thermal_transmittance_signature_kW_m2_K",
                    "rule": "*1000*survey_floor_area_m2",
                    "unit": "kW/(m2 ERA K)",
                    "status": "per_building_measurement_unknown_proxy",
                },
                "heating_capacity_W": rec["heating_capacity_source"],
            },
            "source_area_era_m2": rec.get("building_area_m2"),
            "area_strategy": "existing_area_as_era_proxy_v1",
            "quality_flags": list(rec.get("quality_flags") or []),
        }
        if recipe == "legacy":
            entry["mass_class"] = None
            entry["specific_capacity_J_m2_K"] = (
                rec["C_J_K"] / rec["area_m2"] if rec["area_m2"] else None)
            entry["sources"]["C_J_K"] = (
                "qb_thermal_specific_capacity_Wh_m2_K*area*3600")
        else:
            ctx = building_context[hid]
            evidence = ctx.get("row_evidence") or {}
            entry["sources"]["UA_W_K"]["raw_value"] = evidence.get(
                "qb_thermal_transmittance_signature_kW_m2_K")
            entry["source_record"] = ctx.get("source_record")
            # H-period extrapolation tracks the provenance of the H
            # parameter itself: the modern-class default signature
            # (0.83 W/m2K) or an H/period provenance that had to be
            # defaulted. A single declared period broadcast across
            # components is NOT an extrapolation — it only shares the
            # period evidence between components.
            raw_h = evidence.get(
                "qb_thermal_transmittance_signature_kW_m2_K")
            try:
                raw_h = float(raw_h)
            except (TypeError, ValueError):
                raw_h = None
            entry["h_period_extrapolation"] = (
                raw_h is not None
                and abs(raw_h - GEAK_MODERN_H_SIGNATURE_KW_M2_K) < 1e-10) \
                or any(
                    f.startswith("latest_period_proxy")
                    or f.startswith("period_missing_defaulted")
                    for c in ctx["components"] for f in c["flags"]) \
                or any(
                    c["ratio"] > 0
                    and c.get("h_signature_kW_m2K") is not None
                    and abs(c["h_signature_kW_m2K"]
                            - GEAK_MODERN_H_SIGNATURE_KW_M2_K) < 1e-10
                    for c in ctx["components"])
            entry["h_component_provenance"] = [
                {"period_raw": c["period_raw"], "ratio": c["ratio"],
                 "h_signature_kW_m2K": c.get("h_signature_kW_m2K")}
                for c in ctx["components"]
                if c.get("h_signature_kW_m2K") is not None]
            building = profile["buildings"][ctx["canonical_building_id"]]
            if building["canonical_building_id"] != rec["building_id"]:
                # Matched CSV qb_egid and canonical proxy identity must agree.
                if canonical_building_id(str(rec["building_id"])) \
                        != building["canonical_building_id"]:
                    raise ValueError(
                        f"{hid}: canonical building mismatch "
                        f"{rec['building_id']!r} vs {ctx['canonical_building_id']!r}")
            entry["mass_class"] = building["mass_class"]
            entry["specific_capacity_J_m2_K"] = building[
                "specific_capacity_J_m2_K"]
            entry["C_J_K"] = (building["specific_capacity_J_m2_K"]
                              * rec["area_m2"])
            entry["sources"]["C_J_K"] = (
                f"{GEAK_TABLE_ID}+{recipe}:mass_class="
                f"{building['mass_class']}*area")
            entry["canonical_building_id"] = ctx["canonical_building_id"]
            entry["draw_u"] = building["draw_u"]
        households[hid] = entry
    profile["households"] = households
    return profile


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def thermal_profile_sha256(profile: Mapping[str, Any]) -> str:
    """Content hash; the payload contains no path-dependent fields."""
    return hashlib.sha256(canonical_json(profile)).hexdigest()


def write_thermal_profile(profile: Mapping[str, Any], path: str | Path) -> str:
    """Atomically write the frozen profile; returns its content sha256."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(profile, indent=2, sort_keys=True,
                      allow_nan=False).encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(blob + b"\n")
    tmp.replace(path)
    return thermal_profile_sha256(profile)


def load_thermal_profile(path: str | Path,
                         expected_sha256: str | None = None) -> dict:
    """Load and re-validate a frozen thermal profile; tampering rejects."""
    profile = json.loads(Path(path).read_text())
    if profile.get("schema") != PROFILE_SCHEMA:
        raise ValueError("thermal profile schema mismatch")
    digest = thermal_profile_sha256(profile)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("frozen thermal profile content changed")
    recipe = profile.get("thermal_recipe")
    if recipe not in THERMAL_RECIPES:
        raise ValueError(f"thermal profile recipe unknown: {recipe!r}")
    households = profile.get("households") or {}
    for hid, entry in households.items():
        area, c_jk = entry.get("area_m2"), entry.get("C_J_K")
        if not (isinstance(area, (int, float)) and area > 0
                and isinstance(c_jk, (int, float)) and c_jk > 0):
            raise ValueError(f"{hid}: invalid area/C in thermal profile")
        if recipe != "legacy":
            spec = entry.get("specific_capacity_J_m2_K")
            expected = profile.get("capacity_table", {}).get(
                "values_J_m2_K", {}).get(entry.get("mass_class"))
            if spec is None or expected is None or spec != expected:
                raise ValueError(f"{hid}: capacity/class tampering")
            if abs(c_jk - spec * area) > max(1e-6, spec * area * 1e-12):
                raise ValueError(f"{hid}: C_J_K inconsistent with class*area")
            building = profile.get("buildings", {}).get(
                entry.get("canonical_building_id"))
            if building is None or building["mass_class"] != entry["mass_class"]:
                raise ValueError(f"{hid}: household/building class mismatch")
    return profile
