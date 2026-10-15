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


def run(args):
    # Optional geospatial dependencies are restricted to this offline command.
    from pyproj import Transformer
    import pyproj
    import shapely
    from shapely.geometry import shape, Point
    csv.field_size_limit(sys.maxsize)
    max_clicked_distance_m = getattr(args, "max_clicked_distance_m", 1500)
    if number(max_clicked_distance_m) is None or max_clicked_distance_m <= 0:
        raise ValueError("max clicked distance must be finite and positive")
    output = Path(args.output)
    if output.exists():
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
    wanted = {str(h["postal_code"]).replace(".0", "").zfill(4) for h in households}
    postal = {}
    for f in features:
        key = str(f.get("id", "")).zfill(4)
        if key in wanted:
            geom = shape(f["geometry"])
            postal[key] = postal[key].union(geom) if key in postal else geom
    transform = Transformer.from_crs(2056, 4326, always_xy=True)
    to_lv95 = Transformer.from_crs(4326, 2056, always_xy=True)
    pools = {p: [] for p in postal}
    global_candidates = []
    # Build same-postal pools from exactly the same source points as legacy code.
    for b in buildings.values():
        if eligibility(b, 1):
            continue
        x, y = number(b.get("x")), number(b.get("y"))
        if x is None or y is None:
            continue
        global_candidates.append(b)
        point = Point(*transform.transform(x, y))
        for pc, poly in postal.items():
            if poly.contains(point):
                pools[pc].append(b)
    score = legacy_scorer(args.legacy_matcher)
    used = Counter(h["qb_egid"] for h in households if h["qb_egid"] in buildings and not eligibility(buildings[h["qb_egid"]], h["floor_area_m2"]))
    records, derived, comparisons = [], [], []
    for h, a in zip(households, agents):
        anchor = a.get("assigned_location", {})
        ax, ay = to_lv95.transform(anchor["lon"], anchor["lat"]) if number(anchor.get("lon")) is not None and number(anchor.get("lat")) is not None else (None, None)
        clicked = a.get("assigned_method") == "clicked"
        old = buildings.get(h["qb_egid"])
        reasons = eligibility(old, h["floor_area_m2"]) if old else ["source_egid_missing"]
        chosen, status = old, "retained_compatible_proxy"
        if reasons:
            pc = str(h["postal_code"]).replace(".0", "").zfill(4)
            if clicked and ax is not None:
                chosen = select_replacement(h, global_candidates, score, used,
                    clicked_anchor=(ax, ay), max_distance_m=max_clicked_distance_m)
            elif clicked:
                chosen = None
            else:
                chosen = select_replacement(h, pools.get(pc, []), score, used)
            if chosen:
                used[chosen["egid"]] += 1
                status = "reassigned_clicked_nearest_residential_proxy" if clicked else "reassigned_same_postal_residential_proxy"
            else:
                chosen, status = None, "unresolved_no_eligible_proxy"
        row = dict(h)
        if chosen is not None and chosen["egid"] != h["qb_egid"]:
            for field in fields:
                if field.startswith("qb_"):
                    row[field] = chosen.get(field[3:], "")
        # Unresolved rows retain their original data for audit, explicitly barred
        # from promotion by the manifest; no invented defaults or deleted people.
        record = {"household_id": h["household_id"], "agent_id": a["id"],
                  "original_egid": h["qb_egid"], "selected_egid": chosen["egid"] if chosen else None,
                  "assigned_method_original": a.get("assigned_method"), "status": status,
                  "original_issues": reasons, "interpretation": "building_proxy_identity_unverified",
                  "selected_id_class": chosen.get("id_class") if chosen else None,
                  "selected_use_ratio": chosen.get("ratio") if chosen else None,
                  "residential_era_share": residential_share(chosen) if chosen else None,
                  "source_entity_is_aggregate": "/" in chosen["egid"] if chosen else None,
                  "thermal": thermal_values(chosen, h["floor_area_m2"]) if chosen else {}}
        def distance(b):
            if b is None or ax is None or number(b.get("x")) is None or number(b.get("y")) is None:
                return None
            return math.hypot(float(b["x"]) - ax, float(b["y"]) - ay)
        pc_poly = postal.get(str(h["postal_code"]).replace(".0", "").zfill(4))
        def inside_postal(b):
            if pc_poly is None or b is None or number(b.get("x")) is None or number(b.get("y")) is None:
                return None
            return pc_poly.contains(Point(*transform.transform(float(b["x"]), float(b["y"]))))
        record.update(anchor_to_original_proxy_m=distance(old), anchor_to_selected_proxy_m=distance(chosen),
                      selection_branch="clicked_nearest_within_bound" if clicked and reasons else "postal_attribute_score" if reasons else "retain_compatible_original",
                      selected_anchor_distance_band="<=250m" if distance(chosen) is not None and distance(chosen)<=250 else "250-500m" if distance(chosen) is not None and distance(chosen)<=500 else ">500m" if distance(chosen) is not None else None,
                      original_proxy_inside_survey_postal=inside_postal(old),
                      selected_proxy_inside_survey_postal=inside_postal(chosen),
                      original_to_selected_proxy_m=math.hypot(float(old["x"])-float(chosen["x"]), float(old["y"])-float(chosen["y"])) if old and chosen and all(number(b.get(k)) is not None for b in (old,chosen) for k in ("x","y")) else None,
                      same_postal_polygon_available=str(h["postal_code"]).replace(".0", "").zfill(4) in postal,
                      selected_match_score=score(h, chosen) if chosen else None,
                      selected_heating_source=chosen.get("source_heating") if chosen else None,
                      selected_heating_system=chosen.get("system_heating") if chosen else None,
                      selected_heating_labels_aggregate=any("/" in str(chosen.get(k,"")) for k in ("source_heating","system_heating")) if chosen else None,
                      original_attribute_compatibility=score.compatibility(h, old) if old else None,
                      selected_attribute_compatibility=score.compatibility(h, chosen) if chosen else None,
                      selection_reason="retained compatible original proxy" if not reasons else "nearest eligible source point to original clicked anchor within engineering search bound; lexical EGID tie" if chosen and clicked else "highest eligible same-postal legacy score minus reuse penalty" if chosen else "no eligible proxy within branch constraints; original fields retained; exclude from study")
        records.append(record)
        derived.append(row)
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
    output.mkdir(parents=True)
    csv_path = output / "households_with_reassigned_qbuildings.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields); w.writeheader(); w.writerows(derived)
    (output / "assignments.json").write_text(json.dumps(records, indent=2) + "\n")
    with (output / "comparison_all_households.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, comparisons[0].keys()); w.writeheader(); w.writerows(comparisons)
    summary = {"schema_version": 1, "households": len(households),
               "status_counts": dict(Counter(r["status"] for r in records)),
               "changed_egid_count": sum(r["selected_egid"] is not None and r["original_egid"] != r["selected_egid"] for r in records),
               "nonbuilding_fields_identical": True,
               "sources": {k: {"path": str(getattr(args, k)), "sha256": digest(getattr(args, k))} for k in ("households", "agents", "qbuildings", "postal", "legacy_matcher")},
               "derived_csv_sha256": digest(csv_path),
               "assignments_sha256": digest(output / "assignments.json"),
               "crosswalk_verification": crosswalk_report,
               "max_clicked_distance_m": max_clicked_distance_m,
               "matcher_implementation": {"path": __file__, "sha256": digest(__file__)},
               "runtime": {"python": sys.version, "pyproj": pyproj.__version__, "shapely": shapely.__version__},
               "rules": "pure residential I/II ERA share=1; positive finite C/H/signature; dwelling<=ERA; retain eligible proxies; clicked repairs nearest eligible source point to unchanged assigned anchor within explicit engineering search bound, independent of postal polygon; unlocated repairs in same postal polygon; legacy score with apartment area/rooms equality bonuses removed, >YYYY age fixed, aggregate periods receive no age bonus; aggregate fuel/system canonicalization retains legacy priority and is explicitly flagged; deterministic full-pool score minus 0.35 reuse for postal branch, lexical EGID tie; unresolved retained and flagged; design signature allocation area/ERA"}
    (output / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: summary[k] for k in ("households", "status_counts", "changed_egid_count")}, indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for field in ("data-root", "households", "agents", "qbuildings", "postal", "legacy-matcher", "output"):
        p.add_argument("--" + field, required=True)
    p.add_argument("--max-clicked-distance-m", type=float, default=1500,
                   help="Engineering search bound from unchanged observed anchor; not verified address accuracy")
    run(p.parse_args())


def load_verified_bundle(bundle, data_root):
    """Return derived rows plus explicit unresolved IDs after binding all inputs.

    Canonical identity and behavior always come from the original data root.
    A bundle supplies only QBuildings attributes; it cannot rewrite a persona.
    """
    from .study.normalization import verify_bound_crosswalk
    bundle = Path(bundle)
    manifest = json.loads((bundle / "manifest.json").read_text())
    _, verified = verify_bound_crosswalk(data_root)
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
    if fields != derived_fields or len(original) != len(rows) or len(records) != len(rows):
        raise ValueError("Building assignment schema/cardinality mismatch")
    unresolved = set()
    for old, new, record in zip(original, rows, records):
        if any(old[k] != new[k] for k in fields if not k.startswith("qb_")):
            raise ValueError("Building assignment modified nonbuilding household fields")
        if record["household_id"] != old["household_id"] or record["original_egid"] != old["qb_egid"]:
            raise ValueError("Building assignment identity mismatch")
        if record["selected_egid"] is None:
            if not record["status"].startswith("unresolved_") or old != new:
                raise ValueError("Invalid unresolved assignment")
            unresolved.add(old["household_id"])
        else:
            source = {k[3:]: v for k, v in new.items() if k.startswith("qb_")}
            source.update(id_class=record["selected_id_class"], ratio=record["selected_use_ratio"])
            if record["selected_egid"] != new["qb_egid"] or eligibility(source, new["floor_area_m2"]):
                raise ValueError("Selected assignment fails thermal/use/area eligibility")
    return {r["household_id"]: r for r in rows}, unresolved, manifest


if __name__ == "__main__":
    main()
