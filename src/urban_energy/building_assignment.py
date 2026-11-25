"""Reproducible, offline repair of inherited QBuildings proxies.

This module never changes household identity, survey fields or activity anchors.
QBuildings heating signature is design/sizing power, not installed equipment.
"""
from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from collections import Counter

from .study.thermal_recipes import building_components, canonical_building_id, components_signature


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def residential_share(row):
    """REHO Roman use classes and corresponding ERA fractions, including repeats."""
    classes = str(row.get("id_class", "")).split("/")
    ratios = [number(x) for x in str(row.get("ratio", "")).split("/")]
    if len(classes) != len(ratios) or any(x is None or x < 0 for x in ratios):
        return None
    if not math.isclose(sum(ratios), 1, abs_tol=1e-5):
        return None
    return sum(r for c, r in zip(classes, ratios) if c.strip() in {"I", "II"})


def eligibility(row, dwelling_area):
    reasons = []
    share = residential_share(row)
    if share is None:
        reasons.append("invalid_use_class_ratio")
    elif share < 1 - 1e-8 or not set(str(row.get("id_class", "")).split("/")) <= {"I", "II"}:
        reasons.append("mixed_or_nonresidential")
    area = number(dwelling_area)
    era = number(row.get("area_era_m2"))
    if area is None or area <= 0:
        reasons.append("invalid_dwelling_area")
    if era is None or era <= 0:
        reasons.append("invalid_building_era")
    elif area is not None and area > era:
        reasons.append("dwelling_exceeds_building_era")
    for field in ("thermal_specific_capacity_Wh_m2_K",
                  "thermal_transmittance_signature_kW_m2_K", "power_heating_signature_kW"):
        x = number(row.get(field))
        if x is None or x <= 0:
            reasons.append("invalid_" + field)
    return reasons


def thermal_values(row, dwelling_area):
    reasons = eligibility(row, dwelling_area)
    if reasons:
        return {}
    a = float(dwelling_area)
    return {
        "dwelling_area_m2": a,
        "whole_building_era_m2": float(row["area_era_m2"]),
        "heat_capacity_J_K": float(row["thermal_specific_capacity_Wh_m2_K"]) * a * 3600,
        "heat_loss_W_K": float(row["thermal_transmittance_signature_kW_m2_K"]) * a * 1000,
        "allocated_signature_design_power_W": float(row["power_heating_signature_kW"]) * 1000 * a / float(row["area_era_m2"]),
    }


def legacy_scorer(path):
    """Compile only the original pure scoring helpers, with no generator side effects."""
    tree = ast.parse(Path(path).read_text())
    names = {"_norm_text", "_parse_year_range", "_survey_age_to_range", "_canon_energy_source",
             "_canon_heating_system", "_canon_house_type", "_range_overlap_score",
             "_area_similarity_score", "_score_qbuilding_match"}
    helpers = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names]
    if {n.name for n in helpers} != names:
        raise ValueError("Legacy matcher helper set changed")
    for n in helpers:
        n.returns = None
        for arg in n.args.args:
            arg.annotation = None
    ns = {"re": re, "pd": SimpleNamespace(isna=lambda x: x is None or x == "" or (isinstance(x, float) and math.isnan(x)))}
    exec(compile(ast.fix_missing_locations(ast.Module(body=helpers, type_ignores=[])), str(path), "exec"), ns)
    original_period_parser = ns["_parse_year_range"]
    def period_parser(value):
        text = str(value or "").strip()
        if "/" in text:
            # Aggregate construction periods lack an agreed single age; award
            # no age-match bonus rather than using only the first component.
            return None
        match = re.fullmatch(r">\s*(\d{4})", text)
        if match:
            return (int(match.group(1)) + 1, 2500)
        return original_period_parser(value)
    ns["_parse_year_range"] = period_parser

    def score(household, building):
        h = dict(household)
        # Survey area/rooms describe a dwelling; QBuildings ERA describes a whole
        # block. For apartments feasibility replaces the legacy equality bonus.
        if ns["_canon_house_type"](h.get("house_type")) == "apartment":
            h["floor_area_m2"] = None
            h["rooms"] = None
        return ns["_score_qbuilding_match"](h, building)
    def compatibility(household, building):
        pairs = (("heating_source", "energy_source_space_heating", "source_heating", "_canon_energy_source"),
                 ("heating_system", "space_heating_system", "system_heating", "_canon_heating_system"),
                 ("hotwater_source", "energy_source_hot_water", "source_hotwater", "_canon_energy_source"))
        result = {}
        for label, survey_key, qb_key, helper in pairs:
            survey_value, proxy_value = household.get(survey_key), building.get(qb_key)
            canonical_survey, canonical_proxy = ns[helper](survey_value), ns[helper](proxy_value)
            known = lambda value: value not in {None, "", "not determined", "unknown"}
            result[label] = {"survey": survey_value, "proxy": proxy_value,
                             "legacy_canonical_agreement": canonical_survey == canonical_proxy if known(canonical_survey) and known(canonical_proxy) else None,
                             "aggregate_label": "/" in str(proxy_value or "")}
        result["construction_period"] = {"survey": household.get("building_age_band"), "proxy": building.get("period")}
        result["dwelling_type"] = household.get("house_type")
        return result
    score.compatibility = compatibility
    return score


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames


def select_replacement(household, candidates, score, used, *, clicked_anchor=None,
                       max_distance_m=1500):
    """Preserve location branch: clicked nearest, unlocated postal score."""
    eligible = [b for b in candidates if not eligibility(b, household["floor_area_m2"])]
    if clicked_anchor is not None:
        ax, ay = clicked_anchor
        distances = [(math.hypot(float(b["x"])-ax, float(b["y"])-ay), b["egid"], b)
                     for b in eligible if number(b.get("x")) is not None and number(b.get("y")) is not None]
        distances = [entry for entry in distances if entry[0] <= max_distance_m]
        return min(distances, key=lambda entry: (entry[0], entry[1]))[2] if distances else None
    return min(eligible, key=lambda b: (-score(household, b) + 0.35 * used[b["egid"]], b["egid"])) if eligible else None


def proxy_components(building):
    return building_components(
        {"selected_id_class": building.get("id_class"),
         "selected_use_ratio": building.get("ratio")},
        {"qb_period": building.get("period")},
    )


SURVEY_AGE_RANGES = {
    "Pre-1980": (0, 1979), "1980–2000": (1980, 2000),
    "2001–2010": (2001, 2010), "After 2010": (2011, 9999),
}
SURVEY_TYPES = {"Apartment": "I", "Detached house": "II"}
DISTANCE_ORIGINS = {"original_clicked_anchor", "previous_proxy_continuity", "unavailable"}


def period_range(token):
    if token.startswith("<"):
        return 0, int(token[1:]) - 1
    if token.startswith(">"):
        return int(token[1:]) + 1, 9999
    start, end = token.split("-")
    return int(start), int(end)


def compatibility_rank(survey_age, survey_type, components):
    """Rank evidence from all components that can be drawn by GEAK."""
    positive = [c for c in components if c["ratio"] > 0]
    age_grade, age_strength, overlap, gap = "survey_age_unknown", 0, None, None
    if survey_age is not None:
        lo, hi = survey_age
        periods = [(*period_range(c["period_raw"]), c["ratio"]) for c in positive]
        overlaps = [max(0, min(hi, end) - max(lo, start) + 1) for start, end, _ in periods]
        overlap = math.fsum(
            share * years / (end - start + 1)
            for (start, end, share), years in zip(periods, overlaps))
        gap = math.fsum(
            share * max(0, lo - end, start - hi) for start, end, share in periods)
        if all(lo <= start <= end <= hi for start, end, _ in periods):
            age_grade = "contained"
        elif any(overlaps):
            age_grade, age_strength = "partial_overlap", -overlap
        else:
            age_grade, age_strength = "disjoint", gap
    use_share = None
    type_grade = "survey_type_unmapped"
    if survey_type is not None:
        matches = [c["use_class"] == survey_type for c in positive]
        use_share = math.fsum(c["ratio"] for c, matches_type in zip(positive, matches) if matches_type)
        type_grade = "all" if all(matches) else "mixed" if any(matches) else "none"
    age_order = {"survey_age_unknown": 0, "contained": 0, "partial_overlap": 1, "disjoint": 2}
    type_order = {"survey_type_unmapped": 0, "all": 0, "mixed": 1, "none": 2}
    rank = age_order[age_grade], round(age_strength, 12), type_order[type_grade], -round(use_share or 0, 12)
    evidence = {
        "age": age_grade, "type": type_grade, "survey_age_range": survey_age,
        "survey_target_use_class": survey_type,
        "proxy_component_share_matching_type": use_share,
        "component_weighted_overlap_fraction": overlap,
        "component_weighted_age_gap_years": gap,
    }
    return rank, evidence


def survey_compatibility(household, components):
    age = SURVEY_AGE_RANGES.get(household.get("building_age_band", "").strip())
    use = SURVEY_TYPES.get(household.get("house_type", "").strip())
    return compatibility_rank(age, use, components)


def coordinates(row, x="x", y="y"):
    first, second = number(row.get(x)), number(row.get(y))
    return None if first is None or second is None else (first, second)


def postal_code(value):
    return str(value).strip().removesuffix(".0").zfill(4)


def run(args):
    # Optional geospatial dependencies are restricted to this offline command.
    from pyproj import Transformer
    import pyproj
    import shapely
    from shapely.geometry import shape, Point
    from shapely.strtree import STRtree
    csv.field_size_limit(sys.maxsize)
    output = Path(args.output)
    diagnostics_output = getattr(args, "diagnostics_output", None)
    if diagnostics_output is not None:
        diagnostics_output = Path(diagnostics_output)
        if diagnostics_output.exists() or not (output / "manifest.json").is_file():
            raise ValueError("Diagnostics require an existing bundle and a fresh output directory")
    elif output.exists():
        raise ValueError("Output already exists; choose a fresh directory")
    households, fields = read_csv(args.households)
    agents = json.loads(Path(args.agents).read_text())
    from .study.normalization import verify_bound_crosswalk
    crosswalk, crosswalk_report = verify_bound_crosswalk(args.data_root)
    if digest(args.households) != crosswalk_report["source_hashes"]["qb"]:
        raise ValueError("Household input differs from verified crosswalk source")
    # Stream past large footprint polygons; x/y are source point anchors.
    buildings = {}
    source_count = 0
    with open(args.qbuildings, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            source_count += 1
            buildings[r["egid"]] = {k: v for k, v in r.items() if k != "geometry"}
    if len(buildings) != source_count:
        raise ValueError("Nonunique raw EGID entity keys")
    ids = [h["household_id"] for h in households]
    if len(set(ids)) != len(ids) or len(agents) != len(households):
        raise ValueError("Household/agent cardinality or identity failure")
    bound_by_hid = {r["household_id"]: r for r in crosswalk}
    for h, a in zip(households, agents):
        bound = bound_by_hid.get(h["household_id"], {})
        if str(a.get("id")) != bound.get("persona_id") or str(a.get("qbuilding", {}).get("egid")) != bound.get("building_id") or h["qb_egid"] != bound.get("building_id"):
            raise ValueError("Frozen row-order entity crosswalk does not match source")
    features = json.loads(Path(args.postal).read_text())["features"]
    wanted = {postal_code(h["postal_code"]) for h in households}
    postal = {}
    for feature in features:
        key = postal_code(feature.get("id", ""))
        if key in wanted:
            geom = shape(feature["geometry"])
            postal[key] = postal[key].union(geom) if key in postal else geom
    transform = Transformer.from_crs(2056, 4326, always_xy=True)
    to_lv95 = Transformer.from_crs(4326, 2056, always_xy=True)
    postal_keys = list(postal)
    polygons = [postal[key] for key in postal_keys]
    tree = STRtree(polygons)
    pools = {key: [] for key in postal_keys}
    source_counts = Counter()
    missing_coordinates = 0
    source_exclusions = Counter()
    canonical_profiles, conflicting_buildings = {}, set()
    for building in buildings.values():
        location = coordinates(building)
        if location is None:
            missing_coordinates += 1
            continue
        point = Point(*transform.transform(*location))
        codes = [
            postal_keys[i] for i in tree.query(point, predicate="covered_by")
        ]
        source_counts.update(codes)
        if not codes:
            continue
        issues = eligibility(building, 1e-300)
        if issues:
            source_exclusions.update(issues)
            continue
        try:
            components = proxy_components(building)
        except ValueError:
            source_exclusions["invalid_geak_component_metadata"] += 1
            continue
        canonical = canonical_building_id(building["egid"])
        signature = components_signature(components)
        if canonical_profiles.setdefault(canonical, signature) != signature:
            conflicting_buildings.add(canonical)
        for code in codes:
            pools[code].append((building, location, components))
    if conflicting_buildings:
        for code, pool in pools.items():
            unique = [candidate for candidate in pool
                      if canonical_building_id(candidate[0]["egid"]) not in conflicting_buildings]
            source_exclusions["conflicting_canonical_building_metadata"] += len(pool) - len(unique)
            pools[code] = unique
    score = legacy_scorer(args.legacy_matcher)
    records, derived, comparisons, diagnostics = [], [], [], []
    for h, a in zip(households, agents):
        clicked = a.get("assigned_method") == "clicked"
        clicked_lonlat = coordinates(a.get("assigned_location") or {}, "lon", "lat") if clicked else None
        reference = to_lv95.transform(*clicked_lonlat, errcheck=True) if clicked_lonlat else None
        old = buildings.get(h["qb_egid"])
        old_location = coordinates(old) if old else coordinates(h, "qb_x", "qb_y")
        if reference is not None:
            distance_origin = "original_clicked_anchor"
        elif not clicked and old_location is not None:
            reference = old_location
            distance_origin = "previous_proxy_continuity"
        else:
            distance_origin = "unavailable"

        def distance(location):
            if reference is None or location is None:
                return None
            return math.dist(reference, location)

        code = postal_code(h["postal_code"])
        polygon = postal.get(code)
        reasons = eligibility(old, h["floor_area_m2"]) if old else ["source_egid_missing"]
        old_inside = polygon.covers(Point(*transform.transform(*old_location))) if polygon is not None and old_location else None
        if old_inside is not True:
            reasons.append("original_postcode_membership_unverified_or_outside")
        if old:
            try:
                proxy_components(old)
            except ValueError:
                reasons.append("invalid_geak_component_metadata")

        pool = pools.get(code, [])
        area = number(h["floor_area_m2"])
        chosen, grade, selected_distance, best_rank = None, None, None, None
        eligible_count = 0
        nearest_key, nearest_grade = None, None
        # Many candidates share identical component profiles. Reuse each
        # compatibility calculation for identical profiles in this household.
        rank_cache = {}
        if area is not None and area > 0:
            for building, location, components in pool:
                if float(building["area_era_m2"]) < area:
                    continue
                eligible_count += 1
                profile = building["id_class"], building["ratio"], building["period"]
                if profile not in rank_cache:
                    rank_cache[profile] = survey_compatibility(h, components)
                compatibility, evidence = rank_cache[profile]
                separation = distance(location)
                if diagnostics_output is not None and separation is not None:
                    key = separation, building["egid"]
                    if nearest_key is None or key < nearest_key:
                        nearest_key, nearest_grade = key, evidence
                rank = (*compatibility, separation if separation is not None else 0, building["egid"])
                if best_rank is None or rank < best_rank:
                    chosen, grade, selected_distance, best_rank = building, evidence, separation, rank

        if chosen:
            retained = chosen["egid"] == h["qb_egid"]
            status = "retained_compatible_proxy" if retained else "reassigned_same_postal_residential_proxy"
            reason = "best ranked eligible source point in the survey postcode"
        elif polygon is None:
            status, reason = "unresolved_missing_survey_postal_polygon", "survey postcode polygon unavailable"
        elif area is None or area <= 0:
            status, reason = "unresolved_invalid_dwelling_area", "survey dwelling area is missing or nonpositive"
        elif not source_counts[code]:
            status, reason = "unresolved_no_source_candidates", "no source building points covered by the survey postcode"
        elif not pool:
            status, reason = "unresolved_no_eligible_proxy", "no physically and thermally eligible GEAK proxy in survey postcode"
        else:
            status, reason = "unresolved_no_eligible_proxy", "no eligible proxy accommodates the dwelling area"

        row = dict(h)
        if chosen:
            for field in fields:
                if field.startswith("qb_"):
                    row[field] = chosen.get(field[3:], "")
        old_distance = distance(old_location)
        record = {
            "household_id": h["household_id"], "agent_id": a["id"],
            "original_egid": h["qb_egid"], "selected_egid": chosen["egid"] if chosen else None,
            "assigned_method_original": a.get("assigned_method"), "status": status,
            "original_issues": reasons, "interpretation": "building_proxy_identity_unverified",
            "selected_id_class": chosen.get("id_class") if chosen else None,
            "selected_use_ratio": chosen.get("ratio") if chosen else None,
            "residential_era_share": residential_share(chosen) if chosen else None,
            "source_entity_is_aggregate": "/" in chosen["egid"] if chosen else None,
            "thermal": thermal_values(chosen, h["floor_area_m2"]) if chosen else {},
            "survey_postal_code": code, "same_postal_polygon_available": polygon is not None,
            "original_proxy_inside_survey_postal": old_inside,
            "selected_proxy_inside_survey_postal": True if chosen else None,
            "same_postal_source_candidate_count": source_counts[code],
            "same_postal_thermal_candidate_count": len(pool),
            "eligible_candidate_count": eligible_count,
            "match_grade": grade, "selection_branch": "same_postcode_age_type_distance",
            "selection_reason": reason, "distance_origin": distance_origin,
            "selection_distance_m": selected_distance,
            "anchor_to_original_proxy_m": old_distance if clicked else None,
            "anchor_to_selected_proxy_m": selected_distance if clicked else None,
            "original_to_selected_proxy_m": math.dist(old_location, coordinates(chosen)) if old_location and chosen else None,
            "selected_heating_source": chosen.get("source_heating") if chosen else None,
            "selected_heating_system": chosen.get("system_heating") if chosen else None,
            "selected_heating_labels_aggregate": any("/" in str(chosen.get(k, "")) for k in ("source_heating", "system_heating")) if chosen else None,
            "original_attribute_compatibility": score.compatibility(h, old) if old else None,
            "selected_attribute_compatibility": score.compatibility(h, chosen) if chosen else None,
        }
        records.append(record)
        derived.append(row)
        if diagnostics_output is not None:
            click_inside = (polygon.covers(Point(*clicked_lonlat))
                            if polygon is not None and clicked_lonlat is not None else None)
            diagnostics.append({
                "household_id": h["household_id"], "survey_postal_code": code, "status": status,
                "distance_origin": distance_origin, "clicked_anchor_inside_survey_postal": click_inside,
                "eligible_candidate_count": eligible_count,
                "selected_egid": record["selected_egid"], "selected_age_grade": grade["age"] if grade else None,
                "selected_type_grade": grade["type"] if grade else None,
                "selection_distance_m": selected_distance,
                "nearest_eligible_egid": nearest_key[1] if nearest_key else None,
                "nearest_eligible_distance_m": nearest_key[0] if nearest_key else None,
                "nearest_eligible_age_grade": nearest_grade["age"] if nearest_grade else None,
                "nearest_eligible_type_grade": nearest_grade["type"] if nearest_grade else None,
                "additional_distance_for_compatibility_m": (selected_distance - nearest_key[0]
                                                            if nearest_key else None),
            })
        area = number(h["floor_area_m2"])
        era = number(h.get("qb_area_era_m2"))
        power = number(h.get("qb_power_heating_signature_kW"))
        comparisons.append({
            "household_id": h["household_id"], "status": status,
            "original_egid": h["qb_egid"], "selected_egid": record["selected_egid"],
            "original_class_label": h.get("qb_class"),
            "original_id_class": old.get("id_class") if old else None,
            "selected_id_class": record["selected_id_class"],
            "original_issues": ";".join(reasons),
            "dwelling_area_m2": area, "original_building_era_m2": era,
            "selected_building_era_m2": record["thermal"].get("whole_building_era_m2"),
            "original_legacy_allocated_signature_W": power * 1000 * min(1, area / era) if area and era and era > 0 and power else None,
            "selected_allocated_signature_W": record["thermal"].get("allocated_signature_design_power_W"),
            "selected_heat_capacity_J_K": record["thermal"].get("heat_capacity_J_K"),
            "selected_heat_loss_W_K": record["thermal"].get("heat_loss_W_K"),
        })
    assert all(all(h[k] == d[k] for k in fields if not k.startswith("qb_")) for h, d in zip(households, derived))
    if diagnostics_output is not None:
        write_postcode_diagnostics(args, output, diagnostics_output, records, diagnostics)
        return
    output.mkdir(parents=True)
    csv_path = output / "households_with_reassigned_qbuildings.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields); w.writeheader(); w.writerows(derived)
    (output / "assignments.json").write_text(json.dumps(records, indent=2) + "\n")
    with (output / "comparison_all_households.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, comparisons[0].keys()); w.writeheader(); w.writerows(comparisons)
    summary = {"schema_version": 2, "households": len(households),
               "status_counts": dict(Counter(r["status"] for r in records)),
               "changed_egid_count": sum(r["selected_egid"] is not None and r["original_egid"] != r["selected_egid"] for r in records),
               "nonbuilding_fields_identical": True,
               "sources": {k: {"path": str(getattr(args, k)), "sha256": digest(getattr(args, k))} for k in ("households", "agents", "qbuildings", "postal", "legacy_matcher")},
               "derived_csv_sha256": digest(csv_path),
               "assignments_sha256": digest(output / "assignments.json"),
               "crosswalk_verification": crosswalk_report,
               "method": "same_postcode_age_type_distance",
               "source_coverage": {
                   "building_rows": source_count, "rows_missing_coordinates": missing_coordinates,
                   "survey_postcodes": len(wanted), "postcodes_with_geometry": len(postal),
                   "postcodes_with_source_points": len(source_counts.keys() & postal.keys()),
                   "missing_postcode_geometries": sorted(wanted - postal.keys()),
                   "per_postcode_source_counts": {k: source_counts[k] for k in sorted(postal)},
                   "in_postcode_source_exclusion_reasons": dict(source_exclusions),
               },
               "match_age_grade_counts": dict(Counter(r["match_grade"]["age"] for r in records if r["match_grade"])),
               "match_type_grade_counts": dict(Counter(r["match_grade"]["type"] for r in records if r["match_grade"])),
               "distance_origin_counts": dict(Counter(r["distance_origin"] for r in records)),
               "comparison_csv_sha256": digest(output / "comparison_all_households.csv"),
               "matcher_implementation": {"path": __file__, "sha256": digest(__file__)},
               "runtime": {"python": sys.version, "pyproj": pyproj.__version__, "shapely": shapely.__version__},
               "rules": {
                   "coverage": "All available source points covered by the survey postcode geometry, including polygon boundaries. No out-of-postcode fallback.",
                   "eligibility": "Pure residential I/II, positive finite thermal quantities, dwelling area at most building ERA, and valid GEAK component alignment, ratios and periods.",
                   "rank": "Fully contained age first. Partial age uses ERA-weighted share of each component period overlapping the survey band. Disjoint age uses ERA-weighted year gap. Then matching residential class share, distance, and lexical EGID. Only positive-share components contribute. Unknown survey attributes are neutral. No reuse penalty or automatic retention.",
                   "distance": "LV95 distance from original clicked anchor when available, or distance from previous building proxy for postcode-only continuity. For missing references, use EGID after compatibility.",
                   "thermal": "Design signature power allocated by dwelling/ERA. Compatibility diagnostics for fuel and heating system do not affect selection.",
               }}
    (output / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: summary[k] for k in ("households", "status_counts", "changed_egid_count")}, indent=2))


def write_postcode_diagnostics(args, bundle, output, records, diagnostics):
    """Bind the sidecar to the exact existing assignments and source inputs."""
    _, _, manifest = load_verified_bundle(bundle, args.data_root)
    if manifest.get("schema_version") != 2:
        raise ValueError("Diagnostics require a same-postcode assignment bundle")
    recomputed = (json.dumps(records, indent=2) + "\n").encode()
    if hashlib.sha256(recomputed).hexdigest() != manifest["assignments_sha256"]:
        raise ValueError("Recomputed assignments differ from the existing bundle")
    for name, source in manifest["sources"].items():
        if digest(getattr(args, name)) != source["sha256"]:
            raise ValueError(f"Diagnostics input differs from assignment source: {name}")
    output.mkdir(parents=True)
    csv_path = output / "distance_diagnostics.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, diagnostics[0].keys())
        writer.writeheader()
        writer.writerows(diagnostics)
    metadata = {
        "households": len(diagnostics),
        "assignments_sha256": manifest["assignments_sha256"],
        "assignment_manifest_sha256": digest(bundle / "manifest.json"),
        "distance_diagnostics_sha256": digest(csv_path),
        "matcher_implementation_sha256": digest(__file__),
        "clicked_anchor_inside_survey_postal": "True or False for observed clicks when postcode geometry exists. Blank for postcode-only records or unavailable evidence.",
        "nearest_eligible_distance_m": "Distance from the same reference used to choose the proxy, to the nearest physically and GEAK eligible point in the survey postcode before age or type ranking.",
        "additional_distance_for_compatibility_m": "Selected distance minus nearest eligible distance. An outside-postcode click can already be far from the nearest eligible postcode building.",
    }
    (output / "manifest.json").write_text(json.dumps(metadata, indent=2) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for field in ("data-root", "households", "agents", "qbuildings", "postal", "legacy-matcher", "output"):
        p.add_argument("--" + field, required=True)
    p.add_argument("--diagnostics-output",
                   help="Write separate distance diagnostics for an existing --output bundle")
    run(p.parse_args())


def load_verified_bundle(bundle, data_root):
    """Return derived rows plus explicit unresolved IDs after binding all inputs.

    Canonical identity and behavior always come from the original data root.
    A bundle supplies only QBuildings attributes; it cannot rewrite a persona.
    """
    from .study.normalization import verify_bound_crosswalk
    bundle = Path(bundle)
    manifest = json.loads((bundle / "manifest.json").read_text())
    schema = manifest.get("schema_version", 1)
    postcode_method = "same_postcode_age_type_distance"
    postcode_manifest_fields = {
        "source_coverage", "match_age_grade_counts", "match_type_grade_counts",
        "distance_origin_counts", "comparison_csv_sha256",
    }
    if (type(schema) is not int or schema not in {1, 2}
            or (schema == 2 and manifest.get("method") != postcode_method)
            or (schema == 1 and (manifest.get("method") == postcode_method
                                 or postcode_manifest_fields.intersection(manifest)))):
        raise ValueError("Unsupported building assignment schema or method")
    crosswalk, verified = verify_bound_crosswalk(data_root)
    if verified != manifest.get("crosswalk_verification"):
        raise ValueError("Building assignments are bound to another verified crosswalk")
    original, fields = read_csv(Path(data_root) / "raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv")
    derived_path = bundle / "households_with_reassigned_qbuildings.csv"
    assignments_path = bundle / "assignments.json"
    if digest(derived_path) != manifest.get("derived_csv_sha256") or digest(assignments_path) != manifest.get("assignments_sha256"):
        raise ValueError("Building assignment bundle hash mismatch")
    if digest(Path(data_root) / "raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv") != manifest["sources"]["households"]["sha256"]:
        raise ValueError("Building assignment household source mismatch")
    rows, derived_fields = read_csv(derived_path)
    records = json.loads(assignments_path.read_text())
    postcode_record_fields = {
        "survey_postal_code", "same_postal_source_candidate_count",
        "same_postal_thermal_candidate_count", "eligible_candidate_count",
        "match_grade", "distance_origin", "selection_distance_m",
    }
    if schema == 1 and any(record.get("selection_branch") == postcode_method
                           or postcode_record_fields.intersection(record) for record in records):
        raise ValueError("Same-postcode assignment records require schema 2")
    if fields != derived_fields or len(original) != len(rows) or len(records) != len(rows):
        raise ValueError("Building assignment schema/cardinality mismatch")
    unresolved = set()
    canonical_profiles = {}
    identities = {row["household_id"]: row for row in crosswalk}
    for old, new, record in zip(original, rows, records):
        if any(old[k] != new[k] for k in fields if not k.startswith("qb_")):
            raise ValueError("Building assignment modified nonbuilding household fields")
        if record["household_id"] != old["household_id"] or record["original_egid"] != old["qb_egid"]:
            raise ValueError("Building assignment identity mismatch")
        if schema == 2 and str(record.get("agent_id")) != identities[old["household_id"]]["persona_id"]:
            raise ValueError("Building assignment persona identity mismatch")
        if record["selected_egid"] is None:
            if not record["status"].startswith("unresolved_") or old != new:
                raise ValueError("Invalid unresolved assignment")
            unresolved.add(old["household_id"])
        else:
            source = {k[3:]: v for k, v in new.items() if k.startswith("qb_")}
            source.update(id_class=record["selected_id_class"], ratio=record["selected_use_ratio"])
            if record["selected_egid"] != new["qb_egid"] or eligibility(source, new["floor_area_m2"]):
                raise ValueError("Selected assignment fails thermal/use/area eligibility")
        if schema == 2:
            selected = record["selected_egid"] is not None
            code = postal_code(old["postal_code"])
            counts = [record[key] for key in ("eligible_candidate_count",
                      "same_postal_thermal_candidate_count", "same_postal_source_candidate_count")]
            if (record.get("survey_postal_code") != code
                    or record.get("selection_branch") != manifest["method"]
                    or any(type(value) is not int or value < 0 for value in counts)
                    or counts != sorted(counts) or selected != bool(counts[0])):
                raise ValueError("Invalid postcode candidate evidence")
            origin, separation = record["distance_origin"], record["selection_distance_m"]
            clicked = record["assigned_method_original"] == "clicked"
            if (origin not in DISTANCE_ORIGINS
                    or (clicked and origin == "previous_proxy_continuity")
                    or (not clicked and (origin == "original_clicked_anchor"
                          or record["anchor_to_original_proxy_m"] is not None
                          or record["anchor_to_selected_proxy_m"] is not None))
                    or (origin == "original_clicked_anchor"
                        and record["anchor_to_selected_proxy_m"] != separation)
                    or (selected and origin != "unavailable"
                        and (number(separation) is None or separation < 0))
                    or ((origin == "unavailable" or not selected) and separation is not None)):
                raise ValueError("Invalid postcode distance provenance")
            if selected:
                components = proxy_components(source)
                _, grade = survey_compatibility(old, components)
                if grade["survey_age_range"] is not None:
                    grade["survey_age_range"] = list(grade["survey_age_range"])
                expected_status = ("retained_compatible_proxy" if record["selected_egid"] == old["qb_egid"]
                                   else "reassigned_same_postal_residential_proxy")
                if (record["same_postal_polygon_available"] is not True
                        or record["selected_proxy_inside_survey_postal"] is not True
                        or coordinates(source) is None or record["status"] != expected_status
                        or record["match_grade"] != grade
                        or record["thermal"] != thermal_values(source, new["floor_area_m2"])):
                    raise ValueError("Selected assignment fails postcode, compatibility or thermal semantics")
                canonical = canonical_building_id(record["selected_egid"])
                signature = components_signature(components)
                if canonical_profiles.setdefault(canonical, signature) != signature:
                    raise ValueError("Inconsistent GEAK metadata for selected canonical building")
            elif (record["match_grade"] is not None or record["thermal"]
                  or record["selected_proxy_inside_survey_postal"] is not None):
                raise ValueError("Unresolved assignment has selected proxy evidence")
    if schema == 2 and (manifest.get("households") != len(rows)
            or manifest.get("status_counts") != dict(Counter(r["status"] for r in records))):
        raise ValueError("Building assignment counts differ from manifest")
    return {r["household_id"]: r for r in rows}, unresolved, manifest


if __name__ == "__main__":
    main()
