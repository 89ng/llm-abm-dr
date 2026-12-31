"""Meter and comfort paths for the two fixed-CET Gate 4 evenings."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np

DAY = 86400
START = 14 * DAY
END = START + 2 * DAY


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(path)


class Paths:
    """Record actual integration boundaries, including any controller-induced splits."""

    def __init__(self, scenario, *, include_mass=False):
        self.include_mass = include_mass
        self.people = {p.household_id: p.person_id for p in scenario.persons}
        self.energy: dict[str, list[tuple]] = {h: [] for h in self.people}
        self.evening: dict[str, list[tuple]] = {h: [] for h in self.people}

    def step(self, result, manager):
        self.start = result.elapsed_s
        self.targets = result.next_state.households
        for row in result.households:
            hvac = row.hvac_final_energy_kWh
            self.energy[row.household_id].append(
                (
                    self.start,
                    result.interval_end_s,
                    hvac.electricity,
                    row.non_hvac_electricity_kWh,
                    hvac.total_kWh(),
                )
            )

    def segments(self, segments):
        midnight = self.start // DAY * DAY
        for seg in segments:
            if seg.local_start_s + seg.dt_s <= 17 * 3600 or seg.local_start_s >= 23 * 3600:
                continue
            h = seg.household_id
            t = midnight + seg.local_start_s
            occupied = seg.persons_present.get(self.people[h], seg.household_occupied)
            if occupied is None:
                raise ValueError("Missing matched occupancy")
            self.evening[h].append(
                (
                    t,
                    t + seg.dt_s,
                    seg.t_start_C,
                    seg.t_end_C,
                    int(occupied),
                    self.targets[h].room_target_C,
                    *((seg.t_mass_start_C, seg.t_mass_end_C) if self.include_mass else ()),
                )
            )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        arrays = {f"energy_{h}": np.asarray(self.energy[h], dtype=float) for h in self.people}
        arrays.update({f"evening_{h}": np.asarray(self.evening[h], dtype=float) for h in self.people})
        if any(not np.isfinite(a).all() for a in arrays.values()):
            raise ValueError("Missing/non-finite physical measurement")
        np.savez_compressed(path, **arrays)


def _meter(array, start, end):
    """kWh at the private meter. Integrate the logged interval means by overlap."""
    lo, hi = array[:, 0], array[:, 1]
    overlap = np.maximum(0, np.minimum(hi, end) - np.maximum(lo, start))
    if overlap.sum() != end - start or np.any(hi <= lo) or np.any(lo[1:] != hi[:-1]):
        raise ValueError("Discontinuous energy trace")
    return float(np.dot(overlap / (hi - lo), array[:, 2] + array[:, 3]))


def _profile(path):
    with np.load(path, allow_pickle=False) as z:
        return dict(z)


def _episodes(path, people):
    from ..behavior.episodes import Episode

    by_key = {}
    for line in path.read_text().splitlines():
        e = Episode.model_validate_json(line)
        key = (e.household_id, e.evening.isoformat())
        if key in by_key or e.person_id != people[e.household_id]:
            raise ValueError("Inconsistent episode history")
        by_key[key] = e
    return by_key


def _measurements(folder, baseline, cohort, *, days=2, sensitivities=False):
    from dataclasses import asdict

    from .comfort_metrics import (
        StatedTolerance,
        TemperatureSegment,
        paired_evening_metrics,
    )

    arm = _profile(folder / "paths.npz")
    people = {r["household_id"]: r["runtime_agent_id"] for r in cohort}
    episodes = _episodes(folder / "episodes.jsonl", people)

    def evening_path(array, midnight):
        left, right = np.searchsorted(array[:, 0], (midnight, midnight + DAY))
        return [
            TemperatureSegment(x[0], x[1], x[2], x[3], bool(x[4]), x[5], *x[6:])
            for x in array[left:right].tolist()
        ]

    result = []
    for r in cohort:
        h = r["household_id"]
        energy_key, temp_key = "energy_" + h, "evening_" + h
        b, a = baseline[energy_key], arm[energy_key]
        tol = StatedTolerance(**r["tolerance"]) if r["tolerance"] else None
        for day in range(1, days + 1):
            evening = (date(2025, 1, 15) + timedelta(days=day - 1)).isoformat()
            t = START + (day - 1) * DAY
            paths = [evening_path(data[temp_key], t) for data in (baseline, arm)]
            comfort = paired_evening_metrics(*paths, day_start_s=t, tolerance=tol)
            e = episodes.get((h, evening))
            offered = bool(e and e.offered_delta_K is not None)
            record = {
                "person_id": people[h],
                "day": day,
                "stratum": r["stratum"],
                "split": r["split"],
                "episode": e is not None,
                "offered": offered,
                "accepted": bool(e and e.accepted_delta_K is not None),
                "withdrew": bool(e and e.resident_action == "withdraw_dr"),
                "applied_K": (e.applied_delta_K or 0.0) if e else None,
                **asdict(comfort),
            }
            if sensitivities:
                record["household_id"] = h
                for name, threshold, operative in (("C20", 20, False), ("Top_C19", 19, True)):
                    metric = paired_evening_metrics(
                        *paths, day_start_s=t, threshold_C=threshold, operative=operative
                    )
                    record[f"{name}_Kh"] = metric.arm_cold_Kh
                    record[f"delta_{name}_Kh"] = metric.delta_cold_Kh
            for key, lo, hi in (("event", 17, 19), ("rebound", 19, 23), ("day", 0, 24)):
                start, end = t + lo * 3600, t + hi * 3600
                base, actual = _meter(b, start, end), _meter(a, start, end)
                record[key + "_B_kWh"] = base
                record[key + "_kWh"] = actual
                record[key + "_delta_kWh"] = actual - base
            result.append(record)
    if len(episodes) != sum(row["episode"] for row in result):
        raise ValueError("Out-of-window episode")
    return result


def ratio(a, b):
    return a / b if b else None


def _mean(rows, key):
    values = [r[key] for r in rows if r[key] is not None]
    return ratio(sum(values), len(values))


def _summary(rows):
    offered = [r for r in rows if r["offered"]]
    accepted = [r for r in offered if r["accepted"]]
    return {
        "household_evenings": len(rows),
        "offers": len(offered),
        "acceptances": len(accepted),
        "acceptance_rate": _mean(offered, "accepted"),
        "withdrawal_rate": _mean(accepted, "withdrew"),
        "applied_K_per_offer": _mean(offered, "applied_K"),
        "episode_completeness": _mean(rows, "episode"),
        **{
            key: sum(r[key] for r in rows)
            for key in (
                "event_delta_kWh",
                "rebound_delta_kWh",
                "day_delta_kWh",
                "event_kWh",
                "rebound_kWh",
                "day_kWh",
            )
        },
        "C19_Kh_mean": _mean(rows, "arm_cold_Kh"),
        "delta_C19_Kh_mean": _mean(rows, "delta_cold_Kh"),
        "D_service_Kh_mean": _mean(rows, "service_Kh"),
        "f_tail": ratio(sum(r["tail_service_Kh"] for r in rows), sum(r["service_Kh"] for r in rows)),
        "V_stated_Kh_mean": [
            _mean(rows, "stated_excess_lower_Kh"),
            _mean(rows, "stated_excess_upper_Kh"),
        ],
        "V_stated_n": [
            sum(r[k] is not None for r in rows)
            for k in ("stated_excess_lower_Kh", "stated_excess_upper_Kh")
        ],
        "setpoint_violation_certain": _mean(rows, "setpoint_violation_certain"),
        "setpoint_violation_possible": _mean(rows, "setpoint_violation_possible"),
    }


def measure(folder, group, cohort):
    rows = _measurements(folder, _profile(group / "B/paths.npz"), cohort)
    daily = [_summary([r for r in rows if r["day"] == day]) for day in (1, 2)]
    accepted = [{r["person_id"] for r in rows if r["day"] == d and r["accepted"]} for d in (1, 2)]
    return rows, {
        "overall": _summary(rows),
        "days": daily,
        "dev_16": _summary([r for r in rows if r["split"] == "dev_16"]),
        "accepted_again_given_day1": ratio(len(accepted[0] & accepted[1]), len(accepted[0])),
    }


def paired_tost(gold, kimi, *, seed=20261013, draws=10000, days=2):
    """Paired cluster bootstrap. All days travel together in every household resample."""
    import itertools

    def groups(rows):
        keyed = sorted(rows, key=lambda r: (r["person_id"], r["day"]))
        return {key: list(group) for key, group in itertools.groupby(keyed, key=lambda r: r["person_id"])}

    a, b = groups(gold), groups(kimi)
    if (
        not a
        or a.keys() != b.keys()
        or any([r["day"] for r in arm[h]] != list(range(1, days + 1)) for arm in (a, b) for h in a)
    ):
        raise ValueError("Unpaired Gold/Kimi household-days")
    idx = np.random.default_rng(seed).integers(len(a), size=(draws, len(a)))
    tests = {}
    for field, denominator, margin, scale in (
        ("accepted", "offered", 5, 100),
        ("withdrew", "accepted", 5, 100),
        ("applied_K", "offered", 0.2, 1),
        ("arm_cold_Kh", None, 0.1, 1),
        ("event_delta_kWh", None, 5, 100),
        ("rebound_delta_kWh", None, 5, 100),
    ):
        relative = field.endswith("kWh")
        pairs = []
        for arm in (a, b):
            counts = []
            for h in a:
                sample = [r for r in arm[h] if not denominator or r[denominator]]
                counts.append((sum(r[field] for r in sample), len(sample)))
            paired = np.asarray(counts, dtype=float)
            totals = np.vstack([paired.sum(0), paired[idx].sum(1)])
            pairs.append(
                np.divide(
                    totals[:, 0], totals[:, 1], out=np.full(draws + 1, np.nan), where=totals[:, 1] > 0
                )
            )
        delta = (pairs[1] - pairs[0]) * scale
        if relative:
            base = np.abs(pairs[0])
            delta = np.divide(delta, base, out=np.full_like(delta, np.nan), where=base > 1e-9)
        valid = delta[1:][np.isfinite(delta[1:])]
        estimate = float(delta[0]) if np.isfinite(delta[0]) else None
        ci = (
            np.quantile(valid, (0.05, 0.95)).tolist()
            if len(valid) >= draws * 0.95 and estimate is not None
            else None
        )
        tests[field] = {
            "margin": margin,
            "difference": estimate,
            "ci90": ci,
            "valid_draws": len(valid),
            "units": "%"
            if relative
            else "pp"
            if scale == 100
            else "K"
            if field == "applied_K"
            else "K h",
            "verdict": "within_margin" if ci and -margin < ci[0] and ci[1] < margin else "inconclusive",
        }
    return {
        "direction": "Kimi minus Gold",
        "clusters": len(a),
        "draws": draws,
        "seed": seed,
        "method": "paired household percentile bootstrap, two one-sided 5% bounds; development sample",
        "relative_denominator": "absolute Gold mean change from B; undefined near zero",
        "tests": tests,
    }
