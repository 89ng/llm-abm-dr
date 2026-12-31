"""Deterministic fitted-model inputs. Imputations never enter biography evidence."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from ..behavior.adapters.trace import sha256_file
from ..behavior.llm.persona_v4 import PersonaEvidenceV1, load_persona_evidence
from ..nonhvac_fast import compile_population

_FIELDS = (
    "gender",
    "age",
    "children_under_14yrs",
    "Age_of_all_members",
    "floor_area_m2",
    "rooms",
    "ownership",
    "house_type",
    "income",
    "location_type",
)


def prepare_roster(profiles: Iterable[PersonaEvidenceV1]) -> list[dict]:
    rows = []
    for profile in profiles:
        row: dict = {k: profile.field(k).value or "" for k in _FIELDS}
        for k in ("education", "building_age_band"):
            row[k] = profile.field(k).value or "No answer"
        job = (profile.observed("occupation") or "").lower()
        employment = "Non-employed"
        if "full-time employment" in job:
            employment = "Full-time employed"
        elif "part-time employment" in job or "multiple part-time jobs" in job:
            employment = "Part-time employed"
        members = int(profile.observed("Total_number_members") or "0")
        employed = int(profile.observed("Number_of_person_employed") or "0")
        if members < 1 or employed < 0:
            raise ValueError(f"Invalid household size or employment for {profile.household_id}")
        income = profile.observed("income")
        housing = profile.observed("house_type")
        owner = profile.observed("ownership")
        row.update(
            household_id=profile.household_id,
            Total_number_members=members,
            Number_of_person_employed=min(employed, members),
            employed_clamped=employed > members,
            Occupation_category=employment,
            Income_category=(
                "Medium"
                if not income or income.startswith(("50000", "75000"))
                else "Low"
                if income.startswith(("less", "25000"))
                else "High"
            ),
            income_imputed=income is None,
            housing_type="House" if housing and housing.endswith("house") else "Apartment",
            housing_type_imputed=housing in (None, "Other"),
            Ownership_category="Owner" if owner in ("Homeowner", "Co-owner") else "Non-owner",
            ownership_imputed=owner is None,
        )
        rows.append(row)
    if not rows or len({r["household_id"] for r in rows}) != len(rows):
        raise ValueError("Expected a nonempty roster of unique households")
    return rows


def compile_cohort(profiles: Iterable[PersonaEvidenceV1], destination: Path):
    profiles = list(profiles)
    roster = prepare_roster(profiles)
    bundle = compile_population(roster, destination, survey=[p.compiler_row() for p in profiles])
    if list(bundle["ids"]) != [p.household_id for p in profiles]:
        raise ValueError("Compiler changed cohort identity or order")
    path = destination / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest.update(
        survey_sha256=profiles[0].source_sha256,
        crosswalk_sha256=profiles[0].crosswalk_sha256,
        population_sha256=sha256_file(destination / "population.npz"),
        roster_flags={
            r["household_id"]: {k: v for k, v in r.items() if k.endswith(("_imputed", "_clamped"))}
            for r in roster
        },
    )
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return bundle


if __name__ == "__main__":
    root = Path("outputs/wave2a/tier_s")
    evidence = load_persona_evidence()
    rows = json.loads((root / "tier_s.json").read_text())["rows"]
    compile_cohort((evidence[r["runtime_agent_id"]] for r in rows), root / "nonhvac_bundle")
