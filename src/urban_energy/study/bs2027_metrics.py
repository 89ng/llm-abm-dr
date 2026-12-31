"""Matched physical endpoints in household units. Positive F denotes delivered reduction."""

from __future__ import annotations

from collections import defaultdict
from statistics import fmean

from .gate4_metrics import (
    _mean,
    _measurements,
    _profile,
    _summary,
    paired_tost,
    ratio,
    write_json,
)

UNITS = {
    "window": "CET. Event 17–19, rebound 19–23, occupied exposure 17–23. Days 8–9 have no offer.",
    "energy": "Private meter kWh per dwelling per day. Delta is arm minus B.",
    "F": "Mean B minus V event kWh per dwelling per intervention day. Power is the 2-hour mean.",
    "comfort": "Occupied K h per dwelling-evening. Operative proxy is half air plus half mass.",
    "retention": "Fraction of day 1 acceptors accepting on that campaign day. Null for recovery.",
    "aggregation": "Equal dwelling-days for means. Tail is the ratio of sums. Rates are fractions.",
}


def summary(rows):
    result = _summary(rows)
    for key in list(result):
        if key.endswith("_kWh"):
            result[key] /= len(rows)
    for key in ("C20_Kh", "delta_C20_Kh", "Top_C19_Kh", "delta_Top_C19_Kh"):
        result[key + "_mean"] = _mean(rows, key)
    for key in ("event", "rebound", "day"):
        result[key + "_B_kWh"] = _mean(rows, key + "_B_kWh")
    delivered = -result["event_delta_kWh"]
    if rows[0]["day"] <= 7:
        result.update(F_kWh=delivered, F_W=500 * delivered)
    return result


def periods(rows):
    campaign = [r for r in rows if r["day"] <= 7]
    recovery = [r for r in rows if r["day"] > 7]
    first = {r["person_id"] for r in campaign if r["day"] == 1 and r["accepted"]}
    days = []
    for day in range(1, 10):
        current = [r for r in rows if r["day"] == day]
        retained = sum(r["person_id"] in first and r["accepted"] for r in current)
        days.append(
            {
                "day": day,
                "phase": "campaign" if day <= 7 else "recovery",
                "retention": ratio(retained, len(first)) if day <= 7 else None,
                **summary(current),
            }
        )
    return {"campaign": summary(campaign), "recovery": summary(recovery), "days": days}


def describe_rows(rows):
    by_stratum: dict[str, list] = defaultdict(list)
    by_dwelling: dict[str, list] = defaultdict(list)
    for r in rows:
        by_stratum[r["stratum"]].append(r)
        by_dwelling[r["person_id"]].append(r)
    return {
        **periods(rows),
        "strata": {k: periods(group) for k, group in by_stratum.items()},
        "dwellings": {
            k: {
                "household_id": group[0]["household_id"],
                "stratum": group[0]["stratum"],
                "split": group[0]["split"],
                "campaign": summary(group[:7]),
                "recovery": summary(group[7:]),
            }
            for k, group in by_dwelling.items()
        },
    }


def measure(folder, reference, cohort, arm, dest):
    rows = _measurements(
        folder,
        _profile(reference / "paths.npz"),
        cohort,
        days=9,
        sensitivities=True,
    )
    if len(rows) != len(cohort) * 9 or not all(r["episode"] for r in rows):
        raise ValueError("Incomplete nine-day episode coverage")
    for r in rows:
        expected = arm == "V" and r["day"] <= 7 and r["stratum"].endswith("_Individual")
        if expected != r["offered"]:
            raise ValueError("Offer violates campaign calendar or control authority")
    write_json(dest, rows)
    return rows, describe_rows(rows)


def contrasts(runs, references, gold, kimi):
    from .bs2027 import ALPHAS, SEEDS, STRATA, group_id

    index = {(r["group"], r["variant"]): r for r in runs if r["arm"] == "V"}

    def component(stats, cell):
        return (stats if cell == "all" else stats["strata"][cell])["campaign"]["F_kWh"]

    def effects(seed, cell, reference):
        controllers = {}
        for alpha in ALPHAS:
            group = group_id(seed, alpha)
            p1, plus = (component(references[f"{group}/{name}"], cell) for name in ("P1", "P1plus"))
            as1, minus = (
                component(index[group, name][reference], cell) for name in ("AS1", "AS1_Mminus")
            )
            controllers[str(alpha)] = {
                "F_AS1": as1,
                "F_AS1_Mminus": minus,
                "F_P1": p1,
                "F_P1plus": plus,
                "M_alpha": as1 - minus,
                "AS1_minus_P1": as1 - p1,
                "AS1_minus_P1plus": as1 - plus,
                "P1plus_minus_P1": plus - p1,
                "F_AS1_T03_dev": component(
                    index[group_id(seed, alpha, 16), "AS1_T03"][reference], cell
                ),
                "F_AS1_T00_dev": component(index[group, "AS1"]["dev_16"][reference], cell),
            }
            c = controllers[str(alpha)]
            c["T03_minus_T00_dev"] = c["F_AS1_T03_dev"] - c["F_AS1_T00_dev"]
        return {
            "I": controllers["0.25"]["AS1_minus_P1"] - controllers["1.0"]["AS1_minus_P1"],
            "controllers": controllers,
        }

    def mean(values):
        if isinstance(values[0], dict):
            return {k: mean([v[k] for v in values]) for k in values[0]}
        return fmean(values)

    contrasts: dict[str, dict] = {}
    for reference in ("within_policy", "common_cpu_B"):
        contrasts[reference] = {}
        for cell in ("all", *STRATA):
            by_seed = {str(seed): effects(seed, cell, reference) for seed in SEEDS}
            contrasts[reference][cell] = {"by_seed": by_seed, "seed_mean": mean(list(by_seed.values()))}
    return {
        "policy_controller": contrasts,
        "gold_vs_kimi": paired_tost(
            [r for r in gold if r["day"] <= 7],
            [r for r in kimi if r["day"] <= 7],
            days=7,
            seed=SEEDS[0],
        ),
    }
