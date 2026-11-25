"""Scientific invariants for the optional offline proxy repair command."""
import tempfile
import unittest
import csv
import json
import shutil
from argparse import Namespace
from unittest.mock import patch
from collections import Counter
from pathlib import Path
from urban_energy.building_assignment import eligibility, residential_share, thermal_values, digest, legacy_scorer, run, load_verified_bundle, select_replacement, proxy_components, survey_compatibility


def building(**updates):
    row = dict(id_class="I/II", ratio="0.7/0.3", area_era_m2="1000",
               thermal_specific_capacity_Wh_m2_K="100",
               thermal_transmittance_signature_kW_m2_K="0.002",
               power_heating_signature_kW="50", period="1981-1990")
    return row | updates


class BuildingAssignmentTests(unittest.TestCase):
    def test_clicked_distance_precedes_postal_attribute_score_and_is_bounded(self):
        h = dict(floor_area_m2="100")
        close = building(egid="near_outside_postal", x="100", y="0", score=0)
        far = building(egid="far_postal_top_score", x="1000", y="0", score=99)
        score = lambda household, b: b["score"]
        self.assertEqual(select_replacement(h, [far, close], score, Counter(), clicked_anchor=(0, 0))["egid"], close["egid"])
        self.assertIsNone(select_replacement(h, [close], score, Counter(), clicked_anchor=(0, 0), max_distance_m=99))
        self.assertEqual(select_replacement(h, [far, close], score, Counter())["egid"], far["egid"])
    def test_use_classes_and_ratios(self):
        self.assertEqual(residential_share(building()), 1)
        self.assertEqual(residential_share(building(id_class="I/I", ratio="0.5/0.5")), 1)
        self.assertAlmostEqual(residential_share(building(id_class="I/III", ratio="0.3/0.7")), .3)
        self.assertIn("mixed_or_nonresidential", eligibility(building(id_class="IV", ratio="1"), 100))
        self.assertIn("mixed_or_nonresidential", eligibility(building(id_class="I/III", ratio="0.3/0.7"), 100))
        for ratio in ("0.2", "nan/0.3", "0.1/0.3", "-0.1/1.1"):
            self.assertIsNone(residential_share(building(ratio=ratio)))

    def test_area_and_thermal_units(self):
        values = thermal_values(building(), 100)
        self.assertEqual(values["heat_capacity_J_K"], 36_000_000)
        self.assertEqual(values["heat_loss_W_K"], 200)
        self.assertEqual(values["allocated_signature_design_power_W"], 5000)
        self.assertEqual(thermal_values(building(area_era_m2="30"), 170), {})
        self.assertFalse(eligibility(building(area_era_m2="100"), 100))
        for value in ("", "nan", "inf", "0", "-1"):
            self.assertTrue(eligibility(building(power_heating_signature_kW=value), 100))
            self.assertTrue(eligibility(building(), value))

    def test_source_fingerprint_changes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "source.csv"
            p.write_text("household_id\n1\n")
            first = digest(p)
            self.assertEqual(first, digest(p))
            p.write_text("household_id\n2\n")
            self.assertNotEqual(first, digest(p))

    def test_apartment_whole_building_area_is_not_dwelling_similarity(self):
        path = Path(__file__).resolve().parents[1] / "references/legacy/scripts/generate_agents.py"
        score = legacy_scorer(path)
        household = dict(house_type="Apartment", floor_area_m2="350", rooms="12")
        a = building(area_era_m2="400")
        b = building(area_era_m2="2000")
        self.assertEqual(score(household, a), score(household, b))
        self.assertEqual(score(household, a), score(household, a))
        recent = dict(household, building_age_band="After 2010")
        self.assertGreater(score(recent, building(period=">2010")), score(recent, building(period="1981-1990")))
        self.assertEqual(score(recent, building(period="1981-1990/>2010")), score(recent, building()))

    def test_age_and_type_tiers_use_every_positive_component(self):
        household = dict(house_type="Apartment", building_age_band="1980–2000")
        exact = building(id_class="I", ratio="1", period="1991-2000")
        mixed_use = building(period="1991-2000")
        barely_overlapping = building(id_class="I", ratio="1", period="1971-1980")
        mostly_overlapping = building(id_class="I/I", ratio="0.8/0.2", period="1981-1990/1971-1980")
        disjoint = building(id_class="I", ratio="1", period="2001-2005")

        def evaluate(candidate):
            return survey_compatibility(household, proxy_components(candidate))

        ranks = [evaluate(candidate)[0] for candidate in
                 (exact, mixed_use, mostly_overlapping, barely_overlapping, disjoint)]
        self.assertEqual(ranks, sorted(set(ranks)))
        self.assertEqual(evaluate(mixed_use)[1]["type"], "mixed")
        self.assertEqual(evaluate(mostly_overlapping)[1]["age"], "partial_overlap")
        zero_nonmatching = building(ratio="1/0", period="1991-2000/2001-2005")
        self.assertEqual(evaluate(zero_nonmatching), evaluate(exact))
        with self.assertRaisesRegex(ValueError, "ambiguous construction periods"):
            proxy_components(building(id_class="I", ratio="1", period="1981-1990/2001-2005"))
        with self.assertRaisesRegex(ValueError, "unmapped construction period"):
            proxy_components(building(period="1900-2000"))
        _, unknown = survey_compatibility({"house_type": "Terraced house"}, proxy_components(exact))
        self.assertEqual(unknown["type"], "survey_type_unmapped")
        self.assertEqual(unknown["age"], "survey_age_unknown")

    @patch("urban_energy.study.normalization.verify_bound_crosswalk")
    def test_offline_determinism_preservation_and_identity_rejection(self, bound):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            def write_csv(name, rows):
                path = p / name
                with path.open("w", newline="") as f:
                    w = csv.DictWriter(f, rows[0].keys()); w.writeheader(); w.writerows(rows)
                return path
            households = write_csv("households.csv", [
                dict(household_id="0", postal_code="1000", floor_area_m2="100", house_type="Apartment", qb_egid="bad", qb_class="Education", qb_x="2530000", qb_y="1150000", activity_anchor="unchanged0", **{"qb_" + k: v for k, v in building().items()}),
                dict(household_id="1", postal_code="1000", floor_area_m2="", house_type="Apartment", qb_egid="bad", qb_class="Education", qb_x="2530000", qb_y="1150000", activity_anchor="unchanged1", **{"qb_" + k: v for k, v in building().items()})])
            bound.return_value = ([dict(household_id="0", persona_id="42", building_id="bad"), dict(household_id="1", persona_id="50", building_id="bad")], {"source_hashes": {"qb": digest(households)}})
            qbuildings = write_csv("qb.csv", [
                building(egid="bad", id_class="IV", ratio="1", x="2530000", y="1150000", **{"class": "Education"}),
                building(egid="good", x="2530000", y="1150000", **{"class": "Residential"}),
                building(egid="farther", x="2530020", y="1150000", **{"class": "Residential"}),
                building(egid="ambiguous", x="2530000", y="1150000",
                         period="1981-1990/2001-2005/2006-2010", **{"class": "Residential"}),
                building(egid="outside", x="2600000", y="1150000", id_class="I", ratio="1",
                         **{"class": "Residential"})])
            agents = p / "agents.json"
            agents.write_text(json.dumps([dict(id=42, qbuilding={"egid": "bad"}), dict(id=50, qbuilding={"egid": "bad"})]))
            postal = p / "postal.json"
            from pyproj import Transformer
            lon, lat = Transformer.from_crs(2056, 4326, always_xy=True).transform(2530000, 1150000)
            ring = [[lon, 46], [lon + .1, 46], [lon + .1, 48], [lon, 48], [lon, 46]]
            postal.write_text(json.dumps({"features": [{"id": 1000, "geometry": {
                "type": "Polygon", "coordinates": [ring]}}]}))
            args = Namespace(data_root=p, households=households, agents=agents, qbuildings=qbuildings,
                             postal=postal, legacy_matcher=Path(__file__).resolve().parents[1] / "references/legacy/scripts/generate_agents.py", output=p / "first")
            run(args)
            args.output = p / "second"
            run(args)
            canonical = p / "raw/households/hvac_flexibility_household_dataset_with_qbuilding_attributes.csv"
            canonical.parent.mkdir(parents=True)
            shutil.copyfile(households, canonical)
            consumed, unresolved, _ = load_verified_bundle(p / "first", p)
            self.assertEqual(unresolved, {"1"})
            self.assertEqual(consumed["0"]["qb_egid"], "good")
            manifest_path = p / "first/manifest.json"
            original_manifest = manifest_path.read_bytes()
            changed_manifest = json.loads(original_manifest)
            changed_manifest.pop("schema_version")
            manifest_path.write_text(json.dumps(changed_manifest))
            with self.assertRaisesRegex(ValueError, "Unsupported building assignment schema"):
                load_verified_bundle(p / "first", p)
            for key in ("method", "source_coverage", "match_age_grade_counts", "match_type_grade_counts",
                        "distance_origin_counts", "comparison_csv_sha256"):
                changed_manifest.pop(key)
            manifest_path.write_text(json.dumps(changed_manifest))
            with self.assertRaisesRegex(ValueError, "require schema 2"):
                load_verified_bundle(p / "first", p)
            manifest_path.write_bytes(original_manifest)
            args.output = p / "first"
            args.diagnostics_output = p / "diagnostics"
            run(args)
            del args.diagnostics_output
            with (p / "diagnostics/distance_diagnostics.csv").open() as f:
                diagnostic = next(csv.DictReader(f))
            self.assertEqual(diagnostic["clicked_anchor_inside_survey_postal"], "")
            self.assertEqual(diagnostic["nearest_eligible_egid"], "good")
            self.assertEqual(diagnostic["nearest_eligible_distance_m"], "0.0")
            self.assertEqual(diagnostic["additional_distance_for_compatibility_m"], "0.0")
            # A clicked anchor does not authorize an out-of-postcode proxy.
            old_agents, old_postal = agents.read_text(), postal.read_text()
            clicked_agents = json.loads(old_agents)
            clicked_agents[0].update(assigned_method="clicked", assigned_location=dict(lon=lon, lat=lat))
            agents.write_text(json.dumps(clicked_agents)); postal.write_text(json.dumps({"features": []}))
            args.output = p / "clicked_missing_postal"
            run(args)
            clicked_result = json.loads((args.output / "assignments.json").read_text())[0]
            self.assertIsNone(clicked_result["selected_egid"])
            self.assertEqual(clicked_result["status"], "unresolved_missing_survey_postal_polygon")
            self.assertEqual(clicked_result["distance_origin"], "original_clicked_anchor")
            agents.write_text(old_agents); postal.write_text(old_postal)
            args.output = p / "second"
            assignment_file = p / "first/assignments.json"
            assignment_bytes = assignment_file.read_bytes()
            assignment_file.write_text("[]")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                load_verified_bundle(p / "first", p)
            assignment_file.write_bytes(assignment_bytes)
            derived_file = p / "first/households_with_reassigned_qbuildings.csv"
            derived_bytes = derived_file.read_bytes()
            derived_file.write_text(derived_file.read_text().replace("unchanged0", "tampered0"))
            manifest_path = p / "first/manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["derived_csv_sha256"] = digest(derived_file)
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "nonbuilding"):
                load_verified_bundle(p / "first", p)
            derived_file.write_bytes(derived_bytes)
            self.assertEqual(digest(p / "first/assignments.json"), digest(p / "second/assignments.json"))
            results = json.loads((p / "first/assignments.json").read_text())
            self.assertEqual(results[0]["selected_egid"], "good")
            self.assertEqual(results[0]["distance_origin"], "previous_proxy_continuity")
            self.assertEqual(results[0]["selection_distance_m"], 0)
            self.assertIsNone(results[0]["anchor_to_selected_proxy_m"])
            self.assertEqual(results[0]["same_postal_source_candidate_count"], 4)
            self.assertEqual(results[0]["eligible_candidate_count"], 2)
            self.assertIsNone(results[1]["selected_egid"])
            with (p / "first/households_with_reassigned_qbuildings.csv").open() as f:
                result_rows = list(csv.DictReader(f))
            self.assertEqual(result_rows[0]["activity_anchor"], "unchanged0")
            self.assertEqual(result_rows[1]["qb_egid"], "bad")
            with self.assertRaisesRegex(ValueError, "already exists"):
                run(args)
            agents.write_text(json.dumps([dict(id=42, qbuilding={"egid": "wrong"}), dict(id=50, qbuilding={"egid": "bad"})]))
            args.output = p / "third"
            with self.assertRaisesRegex(ValueError, "crosswalk"):
                run(args)


if __name__ == "__main__":
    unittest.main()
