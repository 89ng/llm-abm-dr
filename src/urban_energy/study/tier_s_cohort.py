"""Reproducible Tier S manifests for the postal-matched survey_primary_v1 cohort."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from ..behavior.adapters.trace import sha256_file
from ..behavior.llm.persona_v4 import PersonaEvidenceV1, load_persona_evidence

AUDIT = Path(
    "outputs/postal_matching_2026-11-25/formal_portable_ordinary_final/cohort/cohort_audit.json"
)
ANCHORS = ("hh_0233", "hh_0547", "hh_0005", "hh_0181")
STRATA = tuple(
    f"{heat}_{control}" for heat in ("HP", "No-HP") for control in ("Individual", "Collective")
)
BALANCE = ("tenure", "has_member_65plus", "schedule_type", "laundry")


def clean_stratum(profile: PersonaEvidenceV1, record: dict) -> str | None:
    if (
        not record["included"]
        or record["resolved_status"] != "resolved"
        or record["resolved_technology"]
        in (None, "", "unknown", "conflict", "conversion_unknown", "other_undetermined")
        or any(f.status == "conflicting" for f in profile.evidence.values())
    ):
        return None
    hp = record["resolved_technology"] == "heat_pump"
    if (
        profile.observed("heat_pumps_has") != ("Yes" if hp else "No")
        or profile.heating_control not in ("Individual", "Collective")
        or profile.tenure not in ("Tenant", "Homeowner")
        or profile.has_member_65plus is None
        or not profile.schedule_type
        or not profile.laundry
    ):
        return None
    return f"{'HP' if hp else 'No-HP'}_{profile.heating_control}"


def _balanced(pool: list[PersonaEvidenceV1], anchor: str | None, seed: int):
    """Minimize squared marginal counts within each split and the stratum.

    Not all categories have equal supply, e.g. only one HP collective
    household is always home. Keep quotas hard and marginal balance soft.
    """

    def rank(p):
        return hashlib.sha256(f"{seed}:{p.runtime_agent_id}".encode()).digest()

    candidates = sorted(pool, key=rank)
    labels = {p.runtime_agent_id: tuple((k, getattr(p, k)) for k in BALANCE) for p in pool}
    total: Counter = Counter()
    for split, size in (("dev_16", 4), ("val_48", 12)):
        counts: Counter = Counter()
        selected = []

        def cost(p, counts=counts):
            return sum(counts[k] + total[k] for k in labels[p.runtime_agent_id])

        def update(p, delta, counts=counts):
            for key in labels[p.runtime_agent_id]:
                counts[key] += delta
                total[key] += delta

        for i in range(size):
            if split == "dev_16" and i == 0 and anchor:
                chosen = next(p for p in candidates if p.runtime_agent_id == anchor)
            else:
                chosen = min(candidates, key=cost)
            candidates.remove(chosen)
            selected.append(chosen)
            update(chosen, 1)
        # Each accepted replacement strictly decreases the bounded objective.
        changed = True
        while changed:
            changed = False
            for i, current in enumerate(selected):
                if current.runtime_agent_id == anchor or not candidates:
                    continue
                update(current, -1)
                best = min(candidates, key=cost)
                if cost(best) < cost(current):
                    candidates.remove(best)
                    candidates.append(current)
                    selected[i] = best
                    changed = True
                update(selected[i], 1)
        for profile in selected:
            yield split, profile


def select_tier_s(
    evidence: Mapping[str, PersonaEvidenceV1], audit: dict, *, seed: int = 20261231
) -> dict:
    summary = audit["summary"]
    records = {str(r["household_id"]): r for r in audit["records"]}
    eligible = {k for k, r in records.items() if r["included"]}
    if (
        summary["equipment_recipe"] != "survey_primary_v1"
        or len(eligible) != 829
        or summary["eligible_households"] != len(eligible)
        or eligible != set(map(str, summary["eligible_ids"]))
    ):
        raise ValueError("expected the 829-household survey_primary_v1 audit")
    if (
        len(records) != len(audit["records"])
        or len(evidence) != len(records)
        or {p.household_id for p in evidence.values()} != set(records)
    ):
        raise ValueError("audit and evidence do not form a one-to-one household join")
    pools: dict[str, list[PersonaEvidenceV1]] = {key: [] for key in STRATA}
    for p in evidence.values():
        stratum = clean_stratum(p, records[p.household_id])
        if stratum:
            pools[stratum].append(p)
    anchors = {
        k: p.runtime_agent_id for k, pool in pools.items() for p in pool if p.runtime_agent_id in ANCHORS
    }
    rows = []
    for stratum, pool in pools.items():
        if len(pool) < 16:
            raise ValueError(f"insufficient clean households in {stratum}")
        anchor = anchors.get(stratum) if len(anchors) == 4 else None
        for split, profile in _balanced(pool, anchor, seed):
            rows.append(
                dict(
                    split=split,
                    stratum=stratum,
                    runtime_agent_id=profile.runtime_agent_id,
                    household_id=profile.household_id,
                    survey_id=profile.survey_id,
                    persona_id=profile.persona_id,
                    heating_control=profile.heating_control,
                    heat_pumps_has=profile.observed("heat_pumps_has"),
                    resolved_technology=records[profile.household_id]["resolved_technology"],
                    **{k: getattr(profile, k) for k in BALANCE},
                )
            )
    first = next(iter(evidence.values()))
    return {
        "schema_version": "tier_s.v1",
        "seed": seed,
        "eligible_households": len(eligible),
        "survey_sha256": first.source_sha256,
        "crosswalk_sha256": first.crosswalk_sha256,
        "clean_counts": {k: len(pool) for k, pool in pools.items()},
        "rows": rows,
    }


def generate_manifest(
    output: Path, *, data_root: Path = Path("data/local"), audit_path: Path = AUDIT, seed: int = 20261231
) -> dict:
    manifest = select_tier_s(
        load_persona_evidence(data_root), json.loads(audit_path.read_text()), seed=seed
    )
    manifest["audit_sha256"] = sha256_file(audit_path)
    output.mkdir(parents=True, exist_ok=True)
    (output / "tier_s.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    with (output / "tier_s.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(manifest["rows"][0]))
        writer.writeheader()
        writer.writerows(manifest["rows"])
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, default=Path("data/local"))
    parser.add_argument("--audit-path", type=Path, default=AUDIT)
    parser.add_argument("--seed", type=int, default=20261231)
    result = generate_manifest(**vars(parser.parse_args()))
    print(f"Selected {len(result['rows'])} households from {result['clean_counts']}")
