"""Corrected proxies travel with portable physics while frozen behavior stays exact."""
import copy
import csv
import hashlib
import json
from pathlib import Path
import shutil

import pytest
import yaml

from test_portable_identity import _freeze, _run_moved
from urban_energy.study.cohort import HOUSEHOLD_FILE, TRACE_FILE, thermal_record
from urban_energy.study.experiment import sha256
from urban_energy.study.portable import export_portable
from urban_energy.study.rebranch import rebranch


def _csv(path, rows):
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _refingerprint(task):
    task.pop("task_sha256", None)
    task["task_sha256"] = hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()


def _assignment_freeze(tmp_path, monkeypatch):
    path, data = _freeze(tmp_path)
    matrix = json.loads(path.read_text())
    raw = data / "raw/households"
    original, corrected = [], []
    for hid, area in (("446", "60"), ("668", "90")):
        row = dict(household_id=hid, floor_area_m2=area,
            qb_thermal_specific_capacity_Wh_m2_K="100",
            qb_thermal_transmittance_signature_kW_m2_K="0.002",
            qb_power_heating_signature_kW="50", qb_area_era_m2="1000",
            qb_solar_gain_factor_signature_m2="0", qb_source_heating="Electricity",
            qb_system_heating="Direct electric heating", qb_egid="old-" + hid,
            energy_source_space_heating="Electricity", space_heating_system="Direct electric heating",
            address="private street", biography="unused private text")
        original.append(row)
        corrected.append(dict(row, qb_egid="new-" + hid,
                              qb_thermal_specific_capacity_Wh_m2_K="150",
                              qb_thermal_transmittance_signature_kW_m2_K="0.001",
                              qb_power_heating_signature_kW="40", qb_area_era_m2="2000"))
    _csv(raw / HOUSEHOLD_FILE, original)
    activity = list(csv.DictReader((raw / TRACE_FILE).open()))
    _csv(raw / TRACE_FILE, activity + [dict(r, household_id="668") for r in activity])
    bundle = tmp_path / "assignments"
    bundle.mkdir()
    _csv(bundle / "households_with_reassigned_qbuildings.csv", corrected)
    records = [dict(household_id=r["household_id"], original_egid=old["qb_egid"],
                    selected_egid=r["qb_egid"], selected_id_class="II", selected_use_ratio="1",
                    status="reassigned_clicked_nearest_residential_proxy", thermal={},
                    assigned_location=dict(lon=6.5, lat=46.5), address="private street")
               for old, r in zip(original, corrected)]
    (bundle / "assignments.json").write_text(json.dumps(records))
    bound = dict(crosswalk_sha256="c" * 64, source_hashes={"qb": sha256(raw / HOUSEHOLD_FILE)})
    monkeypatch.setattr("urban_energy.study.normalization.verify_bound_crosswalk", lambda root: ([], bound))
    manifest = dict(crosswalk_verification=bound,
        sources={"households": dict(path=str(raw / HOUSEHOLD_FILE), sha256=sha256(raw / HOUSEHOLD_FILE))},
        derived_csv_sha256=sha256(bundle / "households_with_reassigned_qbuildings.csv"),
        assignments_sha256=sha256(bundle / "assignments.json"),
        rules="valid residential test proxies; unchanged canonical behavior",
        matcher_implementation=dict(path="private/matcher.py", sha256="d" * 64))
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    profile_path = path.parent / "profiles/r000.json"
    template = json.loads(profile_path.read_text())[0]
    profiles = []
    for row in original:
        profile = copy.deepcopy(template)
        for field in ("scenario_person", "policy_profile"):
            profile[field].update(household_id=row["household_id"], person_id="p" + row["household_id"])
            if field == "policy_profile":
                profile[field]["building_id"] = row["qb_egid"]
        profiles.append(profile)
    profile_path.write_text(json.dumps(profiles))
    for task in matrix["tasks"]:
        task["household_ids"] = ["446", "668"]
        for arm in ("no_dr", "with_dr"):
            cfg_path = Path(task[f"{arm}_config"])
            cfg = yaml.safe_load(cfg_path.read_text())
            cfg["scenario"]["persons"] = []
            cfg["closed_loop"]["policy"]["profiles"] = []
            cfg["scenario"]["households"] = []
            cfg["scenario"]["permissions"] = {}
            template_override = cfg["closed_loop"]["household_overrides"]["446"]
            cfg["closed_loop"]["household_overrides"] = {}
            cfg["closed_loop"]["source"]["household_ids"] = ["446", "668"]
            for row, profile in zip(corrected, profiles):
                hid = row["household_id"]
                physics = thermal_record(row)
                for field, destination in (("scenario_person", cfg["scenario"]["persons"]),
                                           ("policy_profile", cfg["closed_loop"]["policy"]["profiles"])):
                    runtime = dict(profile[field])
                    if "building_id" in runtime:
                        runtime["building_id"] = row["qb_egid"]
                    destination.append(runtime)
                cfg["scenario"]["households"].append(dict(household_id=hid, building_id=row["qb_egid"],
                    C_J_K=physics["C_J_K"], UA_W_K=physics["UA_W_K"],
                    heating_capacity_W=physics["heating_capacity_W"], initial_temperature_C=19.5,
                    initial_target_C=20., heating_source="electricity", cop=1.))
                cfg["scenario"]["permissions"]["p" + hid] = ["request_local_setpoint", "accept_dr", "decline_dr", "withdraw_dr"]
                cfg["closed_loop"]["household_overrides"][hid] = dict(copy.deepcopy(template_override), wcc=physics["wcc"])
            cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
            task[f"{arm}_sha256"] = sha256(cfg_path)
        _refingerprint(task)
    matrix["selected_ids"] = ["446", "668"]
    matrix["building_assignments"] = str(bundle)
    matrix["input_hashes"].update({str(p): sha256(p) for p in
        [raw / HOUSEHOLD_FILE, raw / TRACE_FILE, profile_path, bundle / "manifest.json",
         bundle / "assignments.json", bundle / "households_with_reassigned_qbuildings.csv"]})
    path.write_text(json.dumps(matrix))
    return path, data, bundle


def test_corrected_two_household_bundle_relocates_runs_and_rebranches(tmp_path, monkeypatch):
    path, data, assignments = _assignment_freeze(tmp_path, monkeypatch)
    original_profiles = (path.parent / "profiles/r000.json").read_bytes()
    exported = export_portable(path, tmp_path / "bundle", data_root=data)
    moved = tmp_path / "moved"
    shutil.move(exported.parent, moved)
    assert (moved / "profiles/r000.json").read_bytes() == original_profiles
    rows = list(csv.DictReader((moved / "inputs/households.csv").open()))
    assert {r["qb_egid"] for r in rows} == {"new-446", "new-668"}
    assert not {"address", "biography"} & set(rows[0])
    audit = json.loads((moved / "cohort/building_assignment_audit.json").read_text())
    assert audit["selected_ids"] == ["446", "668"]
    assert {r["original_egid"] for r in audit["assignments"]} == {"old-446", "old-668"}
    assert {r["selected_egid"] for r in audit["assignments"]} == {"new-446", "new-668"}
    assert not any(k in json.dumps(audit) for k in ("private street", "assigned_location", "longitude", "biography"))
    cfg = yaml.safe_load(next((moved / "configs").glob("*no_dr*.yaml")).read_text())
    for row, household in zip(rows, cfg["scenario"]["households"]):
        expected = thermal_record(row)
        assert all(household[k] == expected[k] for k in ("C_J_K", "UA_W_K", "heating_capacity_W", "building_id"))
    shutil.rmtree(data)
    shutil.rmtree(assignments)
    shutil.rmtree(path.parent)
    outside = tmp_path / "outside"
    outside.mkdir()
    result = _run_moved(moved, outside)
    assert result.returncode == 0, result.stdout + result.stderr
    branch = rebranch(moved / "matrix.json", tmp_path / "current300", 300)
    result = _run_moved(branch.parent, outside)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (branch.parent / "cohort/building_assignment_audit.json").read_bytes() == (moved / "cohort/building_assignment_audit.json").read_bytes()


@pytest.mark.parametrize("arm,mutation", [("no_dr", "policy_reference"), ("with_dr", "person_reference"),
    ("with_dr", "trait"), ("no_dr", "physics"), ("no_dr", "frozen_reference")])
def test_assignment_export_rejects_refrozen_runtime_tampering(tmp_path, monkeypatch, arm, mutation):
    path, data, assignments = _assignment_freeze(tmp_path, monkeypatch)
    matrix = json.loads(path.read_text())
    task = matrix["tasks"][0]
    config_path = Path(task[f"{arm}_config"])
    cfg = yaml.safe_load(config_path.read_text())
    if mutation == "policy_reference":
        cfg["closed_loop"]["policy"]["profiles"][0]["building_id"] = "wrong"
    elif mutation == "person_reference":
        cfg["scenario"]["persons"][0]["building_id"] = "wrong"
    elif mutation == "trait":
        cfg["closed_loop"]["policy"]["profiles"][0]["dr_willingness_category"] = "rarely_never"
    elif mutation == "physics":
        cfg["scenario"]["households"][0]["C_J_K"] *= 2
    else:
        profile_path = path.parent / "profiles/r000.json"
        profiles = json.loads(profile_path.read_text())
        profiles[0]["policy_profile"]["building_id"] = "wrong_original"
        profile_path.write_text(json.dumps(profiles))
        matrix["input_hashes"][str(profile_path)] = sha256(profile_path)
    config_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    task[f"{arm}_sha256"] = sha256(config_path)
    _refingerprint(task)
    path.write_text(json.dumps(matrix))
    with pytest.raises(ValueError, match="profile|building config"):
        export_portable(path, tmp_path / "bundle", data_root=data)
    assert not (tmp_path / "bundle").exists()


def test_assignment_export_rechecks_canonical_provenance_before_output(tmp_path, monkeypatch):
    path, data, assignments = _assignment_freeze(tmp_path, monkeypatch)
    original = data / "raw/households" / HOUSEHOLD_FILE
    original.write_text(original.read_text().replace("old-446", "wrong"))
    with pytest.raises(ValueError, match="source mismatch"):
        export_portable(path, tmp_path / "bundle", data_root=data)
    assert not (tmp_path / "bundle").exists()
