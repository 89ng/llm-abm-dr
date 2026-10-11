"""Household-table data-quality audit and explicit reject/impute policy.

Implements the cleaning rules of docs/handoff/tasks/M3_DATA_REPLAY.md /
05_REPLAY_TESTING.md.  Every issue is classified, never silently fixed:

- ``missing_load``        household has no 15-min load rows at all (e.g. 358)
- ``aggregate_missing``   declared share of total_kw cells missing (e.g. 669)
- ``missing_thermal``     QBuildings thermal capacity/transmittance/power all
                          empty, or survey energy_source_space_heating empty
                          (e.g. 153, 255)
- ``zero_area``           qb_area_era_m2 == 0 (e.g. 805, 889)
- ``missing_floor_area``  survey floor_area_m2 empty (e.g. 2, 3)
- ``no_heat_source``      qb_source_heating empty / "No heat generator"
                          while the survey may disagree -> conflict flag
                          (e.g. 44, 554); neither side auto-wins
- ``type_sentinel``       housing_type '0.0'/empty, house_type empty
- ``composite_source``    '/'-joined multi-source heating strings (cannot be
                          treated as a single carrier)
- ``shared_egid``         qb_egid shared by >1 household -- recorded, never an
                          automatic heating-coupling claim

``apply_policy`` then maps each issue to ``reject`` / ``flag`` /
``impute:<source-field>`` per an explicit policy table; outcomes are
assertable in tests (D06).
"""
from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

EMPTY = {"", "0.0", "nan", "none", "null"}


@dataclass
class Issue:
    code: str
    severity: str          # reject | flag | impute
    detail: str
    impute_source: str | None = None


@dataclass
class HouseholdQuality:
    household_id: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def rejected(self) -> bool:
        return any(i.severity == "reject" for i in self.issues)

    @property
    def codes(self) -> list[str]:
        return [i.code for i in self.issues]


@dataclass
class DataQualityReport:
    households: list[HouseholdQuality]
    counts: Counter

    def rejected_ids(self) -> list[str]:
        return [h.household_id for h in self.households if h.rejected]

    def flagged(self, code: str) -> list[str]:
        return [h.household_id for h in self.households
                if code in h.codes]


def _v(row: dict, col: str) -> str:
    return (row.get(col) or "").strip()


def audit_row(row: dict, *, has_load_rows: bool | None = None,
              missing_total_share: float = 0.0,
              missing_total_threshold: float = 0.5) -> HouseholdQuality:
    """Classify one household-table row (survey columns + optional qb_*)."""
    hid = _v(row, "household_id") or _v(row, "id")
    issues: list[Issue] = []

    if has_load_rows is False:
        issues.append(Issue("missing_load", "flag",
                            "no rows in 15-minute dataset"))
    if missing_total_share > 0:
        sev = "flag"
        issues.append(Issue(
            "aggregate_missing", sev,
            f"total_kw missing for {missing_total_share:.0%} of cells"))
    if (not _v(row, "qb_thermal_specific_capacity_Wh_m2_K")
            and not _v(row, "qb_thermal_transmittance_signature_kW_m2_K")
            and not _v(row, "qb_power_heating_signature_kW")):
        # only meaningful when qb columns exist in the row at all
        if any(k.startswith("qb_") for k in row):
            issues.append(Issue("missing_thermal", "reject",
                                "qb thermal signature fields all empty"))
    if not _v(row, "energy_source_space_heating"):
        issues.append(Issue("missing_heat_source_survey", "flag",
                            "survey energy_source_space_heating empty"))
    try:
        if _v(row, "qb_area_era_m2") and float(_v(row, "qb_area_era_m2")) == 0.0:
            # fall back to the survey floor area rather than inventing one
            if _v(row, "floor_area_m2"):
                issues.append(Issue("zero_area", "impute",
                                    "qb_area_era_m2=0 -> impute floor_area_m2",
                                    impute_source="floor_area_m2"))
            else:
                issues.append(Issue("zero_area", "reject",
                                    "qb_area_era_m2=0 and no fallback area"))
    except ValueError:
        issues.append(Issue("zero_area", "reject",
                            "qb_area_era_m2 unparseable"))
    if not _v(row, "floor_area_m2"):
        issues.append(Issue("missing_floor_area", "flag",
                            "survey floor_area_m2 empty"))
    qbsys = _v(row, "qb_system_heating")
    qbsrc = _v(row, "qb_source_heating")
    if qbsys == "No heat generator" or (qbsys and not qbsrc):
        detail = f"qb_system_heating={qbsys!r} qb_source_heating={qbsrc!r}"
        if _v(row, "energy_source_space_heating"):
            detail += ("; survey source "
                       f"{_v(row, 'energy_source_space_heating')!r} disagrees")
        issues.append(Issue("no_heat_source", "flag", detail))
    if "/" in qbsrc or "/" in qbsys:
        issues.append(Issue("composite_source", "flag",
                            "multi-source heating fields, not a single "
                            "carrier"))
    if _v(row, "housing_type") in {"", "0.0"} or not _v(row, "house_type"):
        issues.append(Issue("type_sentinel", "flag",
                            f"housing_type={_v(row,'housing_type')!r} "
                            f"house_type={_v(row,'house_type')!r}"))
    return HouseholdQuality(hid, issues)


def audit_household_rows(
    rows: list[dict],
    *,
    load_ids: set[str] | None = None,
    missing_total: dict[str, float] | None = None,
) -> DataQualityReport:
    """Audit a list of household dicts.

    ``load_ids``: household_ids present in the 15-min dataset (``None`` =
    skip the missing-load check).
    ``missing_total``: household_id -> share of missing total_kw cells.
    """
    out: list[HouseholdQuality] = []
    egids: Counter = Counter(
        _v(r, "qb_egid") for r in rows if _v(r, "qb_egid"))
    for row in rows:
        hid = _v(row, "household_id") or _v(row, "id")
        q = audit_row(
            row,
            has_load_rows=(None if load_ids is None else hid in load_ids),
            missing_total_share=(missing_total or {}).get(hid, 0.0),
        )
        if _v(row, "qb_egid") and egids[_v(row, "qb_egid")] > 1:
            q.issues.append(Issue(
                "shared_egid", "flag",
                "qb_egid shared by >1 household; no automatic heating "
                "coupling assumed"))
        out.append(q)
    counts: Counter = Counter()
    for q in out:
        for i in q.issues:
            counts[i.code] += 1
    return DataQualityReport(out, counts)


def load_household_csv(path: str | Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def total_kw_missing_shares(path: str | Path) -> dict[str, float]:
    """Stream the 15-min file once: household_id -> share of missing
    total_kw cells."""
    total: Counter = Counter()
    miss: Counter = Counter()
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            hid = row["household_id"]
            total[hid] += 1
            if not (row.get("total_kw") or "").strip():
                miss[hid] += 1
    return {h: miss[h] / total[h] for h in total}
