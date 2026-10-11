"""One-shot legacy ``entity_crosswalk`` build + verification (D01).

The legacy inputs use three different identifiers:

- ``survey_id``    sparse survey / agents.json id (1..1027 with gaps); the
                   survey CSV and agents.json are in *identical file order*.
- ``household_id`` row-position id 0..984 of the household dataset (and of
                   the 15-minute dataset, verified attribute-identical).
- ``legacy_trace_id``  id 1..10 inside the archived trace CSVs.

Mapping is *file-order + attribute verification*, never ``id - 1``
arithmetic: only the first ~10 survey rows happen to satisfy
``survey_id == row_index + 1``.  ``verify_crosswalk`` therefore *requires*
samples from ``source_row_index >= 10`` to pass, and records per row whether
the arithmetic shortcut would even have been consistent.

Output is written to ``data/local/derived/entity_crosswalk.csv`` (private --
contains source ids -- never committed).  ``runtime_agent_id`` is the stable
in-sim id of namespace ``legacy_household_v0``; new colleague outputs use the
team's unified ids and only get uniqueness/reference checks (D02), never
this table.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .safe_json import SafeJsonError, parse_embedded_json
from .trace import sha256_file

FIELDS = (
    "source_hash", "source_row_index", "survey_id", "persona_id",
    "runtime_agent_id", "household_id", "building_id", "mapping_method",
    "verification_status", "attribute_evidence", "arithmetic_id_minus_1",
    "arithmetic_consistent", "shared_egid", "legacy_trace_id",
)

RUNTIME_NS = "legacy_household_v0"
_SURVEY_ATTRS = ("gender", "age", "Total_number_members", "postal_code")


def _norm_gender(v: str) -> str:
    v = (v or "").strip().lower()
    if v in ("female", "woman", "f", "w"):
        return "f"
    if v in ("male", "man", "m"):
        return "m"
    return v


def _norm(v: str, key: str) -> str:
    v = (v or "").strip()
    if key == "gender":
        return _norm_gender(v)
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return v.lower()


def attr_evidence(a: dict, b: dict, keys: tuple[str, ...],
                  a_keys: dict[str, str] | None = None) -> tuple[int, list[str]]:
    """Count matching attributes; returns (n_matched, mismatched_keys)."""
    a_keys = a_keys or {}
    ok = 0
    bad: list[str] = []
    for k in keys:
        ka = a_keys.get(k, k)
        va, vb = a.get(ka), b.get(k)
        if va in (None, "") or vb in (None, ""):
            continue
        if _norm(str(va), k) == _norm(str(vb), k):
            ok += 1
        else:
            bad.append(k)
    return ok, bad


@dataclass
class CrosswalkRow:
    source_hash: str
    source_row_index: int
    survey_id: str
    persona_id: str
    runtime_agent_id: str
    household_id: str
    building_id: str
    mapping_method: str
    verification_status: str
    attribute_evidence: str
    arithmetic_id_minus_1: str
    arithmetic_consistent: bool
    shared_egid: bool
    legacy_trace_id: str = ""


def _persona_attrs(p: dict) -> dict:
    return {"gender": p.get("gender"), "age": p.get("age"),
            "education": p.get("education")}


def match_trace_ids_to_personas(
    trace_path: str | Path,
    personas: list[dict],
    max_personas: int | None = None,
) -> dict[str, dict]:
    """Match each legacy trace id to a persona by profile attributes.

    Reads the (bounded, multi-layer) ``profile`` column once per agent and
    compares gender/age/education to every persona.  Returns
    ``{trace_id: {persona_id, status, evidence}}`` where status is
    ``verified`` (unique attribute match), ``ambiguous`` or ``no_profile``.
    """
    trace_path = Path(trace_path)
    by_agent: dict[str, dict] = {}
    with open(trace_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if "profile" not in (reader.fieldnames or []):
            return {}
        for row in reader:
            aid = row["id"]
            if aid in by_agent or not row.get("profile"):
                continue
            try:
                prof = parse_embedded_json(row["profile"])
            except SafeJsonError:
                by_agent[aid] = {"persona_id": "", "status": "parse_error",
                                 "evidence": ""}
                continue
            if isinstance(prof, dict):
                by_agent[aid] = prof
    out: dict[str, dict] = {}
    pool = personas[:max_personas] if max_personas else personas
    for aid, prof in by_agent.items():
        if "gender" not in prof:
            out[aid] = {"persona_id": "", "status": "no_profile",
                        "evidence": ""}
            continue
        hits = []
        for p in pool:
            ok, _bad = attr_evidence(
                _persona_attrs(p), prof, ("gender", "age", "education"))
            if ok == 3:
                hits.append(str(p.get("id")))
        evidence = "gender+age+education"
        if len(hits) > 1:
            # refine with discriminating fields: the profile's
            # background_story opens with the persona's first name, and
            # occupation is an independent attribute
            story = str(prof.get("background_story") or "").lower()
            occ = _norm(str(prof.get("occupation") or ""), "occupation")
            refined = []
            for p in pool:
                pid = str(p.get("id"))
                if pid not in hits:
                    continue
                name = str(p.get("name") or "").lower()
                name_hit = bool(name) and name in story
                occ_hit = bool(occ) and _norm(
                    str(p.get("occupation") or ""), "occupation") == occ
                if name_hit and (occ_hit or not occ):
                    refined.append(pid)
            if refined:
                hits = refined
                evidence += "+name_in_story+occupation"
        if len(hits) == 1:
            out[aid] = {"persona_id": hits[0], "status": "verified",
                        "evidence": evidence}
        else:
            out[aid] = {"persona_id": "|".join(hits),
                        "status": "ambiguous" if hits else "no_match",
                        "evidence": f"{len(hits)} candidate personas"}
    return out


def build_crosswalk(
    survey_path: str | Path,
    agents_path: str | Path,
    household_path: str | Path,
    qb_path: str | Path | None = None,
    trace_persona_map: dict[str, dict] | None = None,
    source_hashes: dict[str, str] | None = None,
) -> list[CrosswalkRow]:
    """Build the crosswalk table from the legacy sources."""
    survey_path = Path(survey_path)
    survey_rows = list(csv.DictReader(open(survey_path, newline="",
                                         encoding="utf-8")))
    agents = json.load(open(agents_path, encoding="utf-8"))
    hh_rows = list(csv.DictReader(open(household_path, newline="",
                                       encoding="utf-8")))
    qb_rows = (list(csv.DictReader(open(qb_path, newline="", encoding="utf-8")))
               if qb_path else None)
    shash = (source_hashes or {}).get(str(survey_path)) \
        or sha256_file(survey_path)

    from collections import Counter
    egids = Counter()
    if qb_rows:
        for r in qb_rows:
            e = (r.get("qb_egid") or "").strip()
            if e:
                egids[e] += 1

    # persona_id -> legacy trace id (reverse of trace_persona_map)
    persona_to_trace: dict[str, str] = {}
    for tid, m in (trace_persona_map or {}).items():
        if m.get("status") == "verified" and m.get("persona_id"):
            persona_to_trace[str(m["persona_id"])] = tid

    n = len(survey_rows)
    if len(agents) != n or len(hh_rows) != n:
        raise ValueError(
            f"row count mismatch: survey={n} agents={len(agents)} "
            f"household={len(hh_rows)}")
    rows: list[CrosswalkRow] = []
    for i in range(n):
        s = survey_rows[i]
        a = agents[i]
        h = hh_rows[i]
        evidence: list[str] = []
        status_parts: list[str] = []

        survey_id = str(s.get("id") or "")
        persona_id = str(a.get("id") or "")
        household_id = str(h.get("household_id") or "")

        # check 1: file order aligns survey<->agents (ids identical)
        if survey_id == persona_id:
            evidence.append("order_id_equal")
        else:
            status_parts.append("order_id_mismatch")
        # check 2: attribute equality survey row i <-> household row i
        ok, bad = attr_evidence(s, h, _SURVEY_ATTRS)
        evidence.append(f"attr_match={ok}/{len(_SURVEY_ATTRS)}")
        if bad:
            status_parts.append("attr_mismatch:" + ",".join(bad))
        if household_id != str(i):
            status_parts.append("household_id_not_row_index")
        building = ""
        shared = False
        if qb_rows:
            building = (qb_rows[i].get("qb_egid") or "").strip()
            shared = bool(building) and egids[building] > 1
        status = "verified" if not status_parts else ";".join(status_parts)
        rows.append(CrosswalkRow(
            source_hash=shash, source_row_index=i, survey_id=survey_id,
            persona_id=persona_id,
            runtime_agent_id=f"hh_{int(household_id):04d}" if household_id.isdigit() else "",
            household_id=household_id, building_id=building,
            mapping_method="file_order_attribute_verified",
            verification_status=status,
            attribute_evidence=";".join(evidence),
            arithmetic_id_minus_1=str(int(survey_id) - 1) if survey_id.isdigit() else "",
            arithmetic_consistent=(survey_id.isdigit()
                                   and int(survey_id) - 1 == i),
            shared_egid=shared,
            legacy_trace_id=persona_to_trace.get(persona_id, ""),
        ))
    return rows


def verify_crosswalk(
    rows: list[CrosswalkRow],
    survey_rows: list[dict],
    household_rows: list[dict],
    *,
    required_post_row10_samples: int = 5,
) -> dict:
    """Re-verify a built crosswalk against the sources.

    Fails if verification relies only on the first 10 rows (where the
    arithmetic ``id-1`` coincidence holds) -- samples with
    ``source_row_index >= 10`` are mandatory.
    """
    checked_post10 = 0
    failures: list[str] = []
    for r in rows:
        i = r.source_row_index
        s = survey_rows[i]
        h = household_rows[i]
        if str(s.get("id")) != r.survey_id:
            failures.append(f"row {i}: survey_id changed")
        if str(h.get("household_id")) != r.household_id:
            failures.append(f"row {i}: household_id changed")
        ok, bad = attr_evidence(s, h, _SURVEY_ATTRS)
        if bad:
            failures.append(f"row {i}: attr mismatch {bad}")
        if i >= 10:
            checked_post10 += 1
            if r.arithmetic_consistent:
                # survey_id-1 == row index is only a coincidence; ensure the
                # row is *still* verified by attributes (it is, via ok check)
                pass
    # explicit disproof of arithmetic mapping past the coincidence zone
    disproof = [r.source_row_index for r in rows
                if r.source_row_index >= 10 and not r.arithmetic_consistent]
    return {
        "rows": len(rows),
        "verified_rows": sum(1 for r in rows
                             if r.verification_status == "verified"),
        "post_row10_samples_checked": checked_post10,
        "arithmetic_disproof_rows": disproof[:10],
        "arithmetic_disproof_count": len(disproof),
        "post_row10_requirement_met":
            checked_post10 >= required_post_row10_samples,
        "failures": failures[:20],
        "ok": not failures
            and checked_post10 >= required_post_row10_samples,
    }


def check_canonical_ids(
    ids: list[str],
    known_household_ids: set[str] | None = None,
) -> dict:
    """D02: unified-namespace ids are read as-is -- only uniqueness and
    reference checks, never arithmetic transformation."""
    dup = sorted({i for i in ids if ids.count(i) > 1})
    missing = (sorted(set(ids) - known_household_ids)
               if known_household_ids is not None else [])
    return {"ok": not dup and not missing, "duplicates": dup,
            "unresolved_references": missing, "n_ids": len(ids)}


def write_crosswalk_csv(rows: list[CrosswalkRow], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(asdict(r))
