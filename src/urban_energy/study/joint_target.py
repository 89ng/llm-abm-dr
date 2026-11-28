"""Household gross-electricity target selection and paired study summaries."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np


EVENT_START = np.datetime64("2025-01-15T17:00")
EVENT_END = np.datetime64("2025-01-15T22:00")
RECOVERY_END = EVENT_END + np.timedelta64(72, "h")
EPS = 1e-7
QUOTA_FRACTION = 0.10


@dataclass(frozen=True)
class Candidate:
    variant: str
    thermal: str
    private_event: float
    private_recovery: float
    outside_event: float
    outside_recovery: float
    heat_event: float | None
    heat_recovery: float | None
    cold: float
    hot: float
    delay: float
    actions: tuple
    row: dict

    @property
    def key(self):
        return self.variant, self.thermal


def difference(before, after):
    return None if before is None or after is None else before - after


def meter(candidate):
    if candidate.heat_event is not None:
        return candidate.private_event + candidate.heat_event
    return None


def service(baseline, candidate):
    return difference(meter(baseline), meter(candidate))


def event_comfort_cost(baseline, candidate):
    return max(0.0, candidate.cold - baseline.cold) + max(0.0, candidate.hot - baseline.hot)


def comfort_cost(baseline, candidate):
    recovery_cost = sum(
        max(0.0, float(candidate.row.get(key, 0.0)) - float(baseline.row.get(key, 0.0)))
        for key in ("recovery_occupied_cold_kh", "recovery_occupied_hot_kh")
    )
    return event_comfort_cost(baseline, candidate) + recovery_cost


def select_target(baseline, candidates):
    """Select on gross meter service, occupied discomfort, and completion delay."""
    gross = meter(baseline)
    if gross is None:
        return None, None, "unknown_baseline"
    if gross <= EPS:
        return None, None, "zero_baseline"
    target = QUOTA_FRACTION * gross
    positive = [candidate for candidate in candidates
                if (saved := service(baseline, candidate)) is not None and saved > EPS]
    reaching = [candidate for candidate in positive
                if service(baseline, candidate) >= target - EPS]

    def burden(candidate):
        return (round(comfort_cost(baseline, candidate), 7), candidate.delay,
                len(candidate.actions) + (candidate.thermal != "none"))

    if reaching:
        choice = min(reaching, key=lambda item: (*burden(item), service(baseline, item), item.key))
        return target, choice, "met"
    choice = min([baseline, *positive], key=lambda item: (
        -round(service(baseline, item), 7), *burden(item), item.key))
    return target, choice, "shortfall"


def frontier(baseline, candidates):
    """Keep nondominated service, discomfort, completion delay and rebound points."""
    if meter(baseline) is None:
        return []

    def objectives(candidate):
        rebound = (candidate.private_recovery + candidate.heat_recovery
                   - baseline.private_recovery - baseline.heat_recovery)
        return tuple(round(value, 7) for value in (
            -service(baseline, candidate), comfort_cost(baseline, candidate), candidate.delay, rebound))

    points = {}
    for candidate in sorted(candidates, key=lambda item: (item.key != baseline.key, item.key)):
        if candidate.heat_event is not None and candidate.heat_recovery is not None:
            points.setdefault(objectives(candidate), candidate)
    return [candidate for point, candidate in points.items() if not any(
        other != point and all(left <= right for left, right in zip(other, point)) for other in points)]


def read_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as source:
        return list(csv.DictReader(source))


def write_csv(path, rows):
    if not rows:
        raise ValueError(f"No results for {path}")
    fields = list(dict.fromkeys(field for row in rows for field in row))
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: round(value, 8) if isinstance(value, float) else value
                             for field, value in row.items()})


def flag(text):
    return str(text).strip().lower() in {"1", "true", "yes"}


def number(text):
    if text is None or str(text).strip().lower() in {"", "na", "nan", "null", "none"}:
        return None
    result = float(text)
    if not np.isfinite(result):
        raise ValueError(f"Nonfinite result {text}")
    return result


def local_timestamp(value):
    return np.datetime64(str(value)[:19], "s")


def appliance_data(directory):
    options = defaultdict(dict)
    with np.load(directory / "appliance_profiles.npz", allow_pickle=False) as profiles:
        stamps = np.array([local_timestamp(stamp) for stamp in profiles["timestamps"]])
        channels = {name: index for index, name in enumerate(profiles["channels"])}
        columns = [channels["private_meter_w"], channels["outside_meter_w"]]
        expected = np.arange(EVENT_START, RECOVERY_END, np.timedelta64(15, "m"))
        mask = (stamps >= EVENT_START) & (stamps < RECOVERY_END)
        if not np.array_equal(stamps[mask], expected):
            raise ValueError("Appliance profiles do not cover the event and recovery in quarter-hours")
        values = profiles["values"][:, mask, :][:, :, columns]
        if not np.isfinite(values).all() or (values < -EPS).any():
            raise ValueError("Appliance meter values must be nonnegative and finite")
        hourly = {str(variant): series.reshape(-1, 4, len(columns)).sum(axis=1) / 4000.0
                  for variant, series in zip(profiles["variant_id"], values, strict=True)}
    for row in read_csv(directory / "appliance_options.csv"):
        hid, variant = row["household_id"], row["variant_id"]
        if variant in options[hid]:
            raise ValueError(f"Duplicate appliance option for {hid}, {variant}")
        options[hid][variant] = row
    if set(hourly) != {variant for rows in options.values() for variant in rows}:
        raise ValueError("Appliance meter variants and option definitions differ")
    return options, hourly


def thermal_data(directory):
    options = defaultdict(dict)
    for row in read_csv(directory / "thermal_options.csv"):
        hid = row["household_id"]
        key = row["variant_id"], row["thermal_option_id"]
        if key in options[hid]:
            raise ValueError(f"Duplicate thermal option for {hid}, {key}")
        options[hid][key] = row
    hourly = defaultdict(dict)
    for row in read_csv(directory / "thermal_hourly.csv"):
        key = row["household_id"], row["variant_id"], row["thermal_option_id"]
        stamp = local_timestamp(row["timestamp"])
        if stamp in hourly[key]:
            raise ValueError(f"Duplicate thermal output for {key}, {stamp}")
        hourly[key][stamp] = number(row["hvac_kwh_e"]), number(row["hvac_kwh_th"])
    return options, hourly


def candidates_for(appliance, arrays, thermal):
    candidates = {}
    hours = int((EVENT_END - EVENT_START) / np.timedelta64(1, "h"))
    for (variant, mode), row in thermal.items():
        appliance_option = appliance[variant]
        actions = tuple(json.loads(appliance_option["actions_json"]))
        private, outside = arrays[variant].T
        candidates[variant, mode] = Candidate(
            variant, mode, float(private[:hours].sum()), float(private[hours:].sum()),
            float(outside[:hours].sum()), float(outside[hours:].sum()),
            number(row["event_hvac_kwh_e"]), number(row["recovery_hvac_kwh_e"]),
            float(row["event_occupied_cold_kh"]), float(row["event_occupied_hot_kh"]),
            sum(float(action["completion_delay_minutes"]) for action in actions), actions, row)
    return candidates


def one_variant(options, field):
    variants = [variant for variant, row in options.items() if flag(row[field])]
    if len(variants) != 1:
        raise ValueError(f"Expected one variant for {field}, found {variants}")
    return variants[0]


def outcome_metrics(baseline, candidate, target):
    achieved = service(baseline, candidate)
    wet = baseline.private_event - candidate.private_event
    heat = difference(baseline.heat_event, candidate.heat_event)
    recovery = difference(candidate.heat_recovery, baseline.heat_recovery)
    if recovery is not None:
        recovery += candidate.private_recovery - baseline.private_recovery
    return {
        "gross_event_kwh": meter(candidate),
        "achieved_kwh": achieved,
        "achieved_pct_baseline": (100 * achieved / meter(baseline)
                                  if achieved is not None and meter(baseline) > EPS else None),
        "deficit_kwh": max(0.0, target - achieved) if target is not None and achieved is not None else None,
        "overshoot_kwh": max(0.0, achieved - target) if target is not None and achieved is not None else None,
        "private_non_hvac_event_kwh": candidate.private_event,
        "private_wet_reduction_kwh": wet,
        "hvac_electric_event_kwh": candidate.heat_event,
        "hvac_electric_reduction_kwh": heat,
        "outside_meter_event_kwh": candidate.outside_event,
        "outside_meter_reduction_kwh": baseline.outside_event - candidate.outside_event,
        "private_wet_recovery_increment_kwh": candidate.private_recovery - baseline.private_recovery,
        "hvac_electric_recovery_increment_kwh": difference(candidate.heat_recovery, baseline.heat_recovery),
        "outside_meter_recovery_increment_kwh": candidate.outside_recovery - baseline.outside_recovery,
        "gross_recovery_increment_kwh": recovery,
        "gross_event_plus_recovery_reduction_kwh": difference(achieved, recovery),
        "event_occupied_cold_kh": candidate.cold,
        "event_occupied_hot_kh": candidate.hot,
        "event_added_occupied_cold_kh": candidate.cold - baseline.cold,
        "event_added_occupied_hot_kh": candidate.hot - baseline.hot,
        "event_positive_added_occupied_kh": event_comfort_cost(baseline, candidate),
        "event_and_recovery_positive_added_occupied_kh": comfort_cost(baseline, candidate),
        "total_chores_completion_delay_min": candidate.delay,
        "max_chore_completion_delay_min": max((float(a["completion_delay_minutes"])
                                                for a in candidate.actions), default=0.0),
        "shifted_chores": len(candidate.actions),
        "thermal_option": candidate.thermal,
        "heat_response_status": candidate.row.get("dr_status"),
        "event_thermal_controlled_h": number(candidate.row.get("event_controlled_h")),
        "wet_actions_json": json.dumps(candidate.actions, separators=(",", ":")),
    }


def mode(candidate):
    heat = flag(candidate.row.get("positive_thermal_dr_applied"))
    wet = bool(candidate.actions)
    if heat and wet:
        return "wet_and_heat"
    if heat:
        return "heat"
    return "wet" if wet else "none"


def attribution(candidates, baseline, candidate):
    wet_only = candidates[candidate.variant, "none"]
    heat_only = candidates[baseline.variant, candidate.thermal]
    wet_coupling = difference(baseline.heat_event, wet_only.heat_event)
    heat_isolated = difference(baseline.heat_event, heat_only.heat_event)
    heat_coupled = difference(wet_only.heat_event, candidate.heat_event)
    recovery_wet = difference(wet_only.heat_recovery, baseline.heat_recovery)
    recovery_isolated = difference(heat_only.heat_recovery, baseline.heat_recovery)
    recovery_coupled = difference(candidate.heat_recovery, wet_only.heat_recovery)
    return {
        "wet_only_hvac_gain_effect_kwh": wet_coupling,
        "thermal_only_hvac_electric_reduction_kwh": heat_isolated,
        "thermal_hvac_reduction_given_shifted_wet_kwh": heat_coupled,
        "wet_thermal_interaction_kwh": difference(heat_coupled, heat_isolated),
        "wet_only_recovery_hvac_gain_increment_kwh": recovery_wet,
        "thermal_only_recovery_hvac_electric_increment_kwh": recovery_isolated,
        "thermal_recovery_hvac_increment_given_shifted_wet_kwh": recovery_coupled,
        "wet_thermal_recovery_interaction_increment_kwh": difference(recovery_coupled, recovery_isolated),
    }


def comfort_detail(candidate, size):
    details = {}
    for window, duration in (("event", 5), ("recovery", 72)):
        occupied = number(candidate.row.get(f"{window}_occupied_h"))
        if occupied is not None:
            fraction = occupied / duration
            details[f"{window}_household_occupied_fraction"] = fraction
            details[f"{window}_persons_home_fraction_lower"] = fraction / size
            details[f"{window}_persons_home_fraction_upper"] = fraction
        for direction in ("cold", "hot"):
            name = f"{window}_occupied_{direction}_kh"
            exposure = number(candidate.row.get(name))
            if exposure is not None:
                details[f"{name}"] = exposure
                details[f"{name}_person_kh_lower"] = exposure
                details[f"{name}_person_kh_upper"] = exposure * size
                details[f"{name}_per_capita_kh_lower"] = exposure / size
                details[f"{name}_per_capita_kh_upper"] = exposure
            continuous = f"{window}_max_continuous_{direction}_h"
            details[f"{window}_max_continuous_occupied_{direction}_h"] = number(candidate.row.get(continuous))
    return details


def validate_hourly(candidate, thermal, expected):
    if set(thermal) != set(expected):
        raise ValueError(f"Incomplete event/recovery hourly output for {candidate.key}")
    for window, mask, aggregate in (
        ("event", expected < EVENT_END, candidate.heat_event),
        ("recovery", expected >= EVENT_END, candidate.heat_recovery),
    ):
        values = [thermal[stamp][0] for stamp in expected[mask]]
        if aggregate is None:
            if any(value is not None for value in values):
                raise ValueError(f"Inconsistent unaccountable HVAC channel for {candidate.key}, {window}")
        elif any(value is None for value in values) or not np.isclose(sum(values), aggregate, atol=1e-5):
            raise ValueError(f"Hourly and aggregate HVAC electricity disagree for {candidate.key}, {window}")


def hourly_rows(hid, arm, baseline, candidate, appliance, thermal, expected):
    original = thermal[hid, *baseline.key]
    altered = thermal[hid, *candidate.key]
    meter_original = appliance[baseline.variant]
    meter_altered = appliance[candidate.variant]
    for index, stamp in enumerate(expected):
        private_base, outside_base = map(float, meter_original[index])
        private_arm, outside_arm = map(float, meter_altered[index])
        heat_base, heat_th_base = original[stamp]
        heat_arm, heat_th_arm = altered[stamp]
        gross_base = private_base + heat_base if heat_base is not None else None
        gross_arm = private_arm + heat_arm if heat_arm is not None else None
        yield {
            "household_id": hid, "arm": arm, "timestamp_local": f"{stamp}+01:00",
            "window": "event" if stamp < EVENT_END else "recovery",
            "base_private_non_hvac_kwh": private_base, "arm_private_non_hvac_kwh": private_arm,
            "base_hvac_electric_kwh": heat_base, "arm_hvac_electric_kwh": heat_arm,
            "base_hvac_thermal_kwh": heat_th_base, "arm_hvac_thermal_kwh": heat_th_arm,
            "base_gross_private_kwh": gross_base, "arm_gross_private_kwh": gross_arm,
            "gross_private_reduction_kwh": difference(gross_base, gross_arm),
            "base_outside_meter_kwh": outside_base, "arm_outside_meter_kwh": outside_arm,
            "outside_meter_reduction_kwh": outside_base - outside_arm,
        }


def run(appliance_dir, thermal_dir, output_dir):
    appliance, arrays = appliance_data(appliance_dir)
    thermal, hour = thermal_data(thermal_dir)
    thermal_roster = {row["household_id"]: row for row in read_csv(thermal_dir / "thermal_households.csv")}
    if len(appliance) != 16 or set(appliance) != set(thermal) or set(appliance) != set(thermal_roster):
        raise ValueError("Expected the same 16 households in both fixtures")
    if set(hour) != {(hid, *key) for hid in thermal for key in thermal[hid]}:
        raise ValueError("Hourly and aggregate thermal options differ")
    expected = np.arange(EVENT_START, RECOVERY_END, np.timedelta64(1, "h")).astype("datetime64[s]")
    household_rows, arm_rows, menu_rows, trace_rows = [], [], [], []
    for hid in sorted(appliance, key=int):
        wet = appliance[hid]
        candidates = candidates_for(wet, arrays, thermal[hid])
        wet_base = one_variant(wet, "is_baseline")
        wet_voluntary = one_variant(wet, "is_voluntary")
        baseline = candidates[wet_base, "none"]
        voluntary = candidates[wet_voluntary, "voluntary"]
        size = int(wet[wet_base]["household_size"])
        roster = thermal_roster[hid]
        if size < 1 or size != int(roster["household_members"]):
            raise ValueError(f"Mismatched household size for {hid}")
        if (baseline.heat_event is not None) != flag(roster["hvac_electric_known"]):
            raise ValueError(f"HVAC electric accounting differs from roster for {hid}")
        for item in candidates.values():
            validate_hourly(item, hour[hid, *item.key], expected)
            if (item.heat_event is None) != (baseline.heat_event is None):
                raise ValueError(f"HVAC electric availability changed across arms for {hid}")
        eligible = [item for item in candidates.values()
                    if item.thermal == "none" or item.thermal.startswith("target_")]
        if {item.variant for item in eligible if item.thermal == "none"} != set(wet):
            raise ValueError(f"Missing appliance-only matched thermal runs for {hid}")
        target, choice, status = select_target(baseline, eligible)
        pareto = {item.key for item in frontier(baseline, eligible)}
        for item in candidates.values():
            menu_rows.append({
                "household_id": hid, "appliance_variant": item.variant,
                "is_baseline": item.key == baseline.key, "is_realized_voluntary": item.key == voluntary.key,
                "is_target_selected": choice is not None and item.key == choice.key,
                "is_target_eligible": item.thermal == "none" or item.thermal.startswith("target_"),
                "is_pareto": (item.key in pareto if target is not None else None),
                **outcome_metrics(baseline, item, target), **attribution(candidates, baseline, item),
            })
        for arm, item in (("baseline", baseline), ("voluntary", voluntary), ("target", choice)):
            if item is None:
                continue
            metrics = outcome_metrics(baseline, item, target)
            detail = comfort_detail(item, size)
            for direction in ("cold", "hot"):
                field = f"recovery_occupied_{direction}_kh"
                detail[f"recovery_added_occupied_{direction}_kh"] = difference(
                    detail.get(field), number(baseline.row.get(field)))
            arm_rows.append({"household_id": hid, "arm": arm, "appliance_variant": item.variant,
                             **metrics, **attribution(candidates, baseline, item), **detail})
            trace_rows.extend(hourly_rows(hid, arm, baseline, item, arrays, hour, expected))
        max_wet = max(baseline.private_event - item.private_event for item in eligible if item.thermal == "none")
        wet_evidence = wet[wet_base]
        qualifying = int(wet_evidence["qualifying_private_group_count"])
        eligible_wet = int(wet_evidence["eligible_private_group_count"])
        if not qualifying:
            wet_status = "no_qualifying_private_wet_group"
        elif not eligible_wet:
            wet_status = "qualifying_groups_blocked"
        elif max_wet <= EPS:
            wet_status = "no_positive_private_wet_service"
        else:
            wet_status = "positive_private_wet_opportunity"
        row = {
            "household_id": hid, "household_size": size,
            "heat_source": baseline.row.get("heat_source"),
            "gross_baseline_kwh": meter(baseline), "target_kwh": target, "target_status": status,
            "baseline_private_non_hvac_event_kwh": baseline.private_event,
            "baseline_hvac_electric_event_kwh": baseline.heat_event,
            "max_private_wet_opportunity_kwh": max_wet,
            "baseline_occupied_cold_kh": baseline.cold,
            "baseline_occupied_hot_kh": baseline.hot,
            "private_wet_menu_status": wet_status,
            "private_wet_event_groups": int(wet_evidence["event_private_group_count"]),
            "private_wet_qualifying_groups": qualifying, "private_wet_eligible_groups": eligible_wet,
            "private_wet_group_statuses_json": wet_evidence["private_group_statuses_json"],
            "thermal_target_menu_available": any(item.thermal.startswith("target_") for item in eligible),
            "thermal_target_eligibility_reason": roster["target_eligibility_reason"],
        }
        if status == "shortfall" and service(baseline, choice) <= EPS:
            row["target_limitation"] = "no_positive_private_meter_service"
        elif status == "shortfall":
            row["target_limitation"] = "positive_menu_service_below_quota"
        elif status != "met":
            row["target_limitation"] = status
        summary_fields = ("achieved_kwh", "achieved_pct_baseline", "deficit_kwh", "overshoot_kwh",
                          "private_wet_reduction_kwh", "hvac_electric_reduction_kwh",
                          "gross_recovery_increment_kwh", "gross_event_plus_recovery_reduction_kwh",
                          "event_added_occupied_cold_kh",
                          "event_added_occupied_hot_kh", "total_chores_completion_delay_min")
        for arm, item in (("voluntary", voluntary), ("target", choice)):
            metrics = outcome_metrics(baseline, item, target) if item is not None else {}
            row[f"{arm}_mode"] = mode(item) if item is not None else "not_applicable"
            row[f"{arm}_appliance_variant"] = item.variant if item is not None else None
            row[f"{arm}_thermal_option"] = item.thermal if item is not None else None
            row[f"{arm}_heat_response_status"] = item.row.get("dr_status") if item is not None else None
            row.update({f"{arm}_{field}": metrics.get(field) for field in summary_fields})
        household_rows.append(row)

    files = [appliance_dir / "appliance_options.csv", appliance_dir / "appliance_profiles.npz",
             thermal_dir / "thermal_options.csv", thermal_dir / "thermal_hourly.csv",
             thermal_dir / "thermal_households.csv", thermal_dir / "thermal_manifest.json"]
    fingerprints = {path.name: sha256(path) for path in files}
    report_text = report(household_rows)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_csv(output_dir / "households.csv", household_rows)
    write_csv(output_dir / "arm_details.csv", arm_rows)
    write_csv(output_dir / "candidate_menu.csv", menu_rows)
    write_csv(output_dir / "hourly_pairs.csv", trace_rows)
    (output_dir / "report.md").write_text(report_text, encoding="utf-8")
    outputs = ["households.csv", "arm_details.csv", "candidate_menu.csv", "hourly_pairs.csv", "report.md"]
    manifest = {
        "event_start_local": f"{EVENT_START}+01:00", "event_end_local_exclusive": f"{EVENT_END}+01:00",
        "recovery_end_local_exclusive": f"{RECOVERY_END}+01:00", "quota_fraction": QUOTA_FRACTION,
        "household_ids": [row["household_id"] for row in household_rows],
        "inputs": fingerprints,
        "outputs": {name: sha256(output_dir / name) for name in outputs},
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return household_rows


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def report(rows):
    applicable = [row for row in rows if row["target_kwh"] is not None]
    unknown = [row["household_id"] for row in rows if row["target_status"] == "unknown_baseline"]
    zero = [row["household_id"] for row in rows if row["target_status"] == "zero_baseline"]
    met = sum(row["target_status"] == "met" for row in rows)
    volunteer_met = sum(row["voluntary_deficit_kwh"] <= EPS for row in applicable)
    total_target = sum(row["target_kwh"] for row in applicable)
    lines = [
        "# Can households cut gross winter evening electricity by 10%?", "",
        f"On Wednesday 15 January 2025, from 17:00 to 22:00 CET, the coordinated menu reached the "
        f"household-specific target in **{met} of {len(applicable)} households with an applicable "
        f"target**. The sampled voluntary response reached it in **{volunteer_met} of "
        f"{len(applicable)}**. The same realized activity and ordinary ventilation drive both arms. "
        "Each row represents one of the 16 original corrected households.", "",
        "| Private electricity across applicable households | Coordinated | Voluntary |",
        "| --- | ---: | ---: |",
        f"| Gross event baseline, kWh | {sum(row['gross_baseline_kwh'] for row in applicable):.2f} | Same |",
        f"| Sum of 10% targets, kWh | {total_target:.2f} | Same |",
    ]
    for label, field in (("Event reduction, kWh", "achieved_kwh"),
                         ("Sum of household deficits, kWh", "deficit_kwh"),
                         ("Sum of household overshoots, kWh", "overshoot_kwh"),
                         ("72-hour recovery increment, kWh", "gross_recovery_increment_kwh"),
                         ("Event plus recovery net reduction, kWh", "gross_event_plus_recovery_reduction_kwh"),
                         ("Total chores completion delay, min", "total_chores_completion_delay_min")):
        totals = [sum(row[f"{arm}_{field}"] for row in applicable) for arm in ("target", "voluntary")]
        lines.append(f"| {label} | {totals[0]:.2f} | {totals[1]:.2f} |")
    lines.extend([
        "", "Reduction is paired baseline minus intervention. Recovery increment is intervention minus "
        "baseline and ends 18 January at 22:00 CET. Household overshoots are shown separately from "
        "deficits since one household's overshoot cannot satisfy another household's quota.", "",
    ])
    if unknown:
        lines.extend([
            f"Households {', '.join(unknown)} have unresolved HVAC electricity. Their gross meter totals, "
            "targets and associated outcomes are unavailable. Their replayed non-HVAC baseline, voluntary "
            "wet contribution and largest private wet reduction available in the menu are reported separately.", "",
        ])
    if zero:
        lines.extend([f"Households {', '.join(zero)} have zero gross event baseline and no applicable quota.", ""])
    wet_opportunities = [row for row in rows if row["max_private_wet_opportunity_kwh"] > EPS]
    no_qualifier = sum(row["private_wet_qualifying_groups"] == 0 for row in rows)
    blocked = sum(row["private_wet_menu_status"] == "qualifying_groups_blocked" for row in rows)
    causes = Counter(status for row in rows for status in json.loads(row["private_wet_group_statuses_json"]).values())
    lines.extend([
        f"{len(wet_opportunities)} of {len(rows)} households had a feasible private wet-load option "
        f"that reduced event electricity. {no_qualifier} had no qualifying private cycle group and "
        f"{blocked} had qualifying groups that were blocked by the replayed constraints. "
        f"The private group ledger records {causes['already_running_or_chain_started']} already underway, "
        f"{causes['overall_stated_refusal']} blocked by stated refusal and "
        f"{causes['no_awake_slot_within_delay_and_horizon']} with no awake slot within the allowed delay and horizon.", "",
        "## Household outcomes", "",
        "Values separated by `/` are coordinated first and voluntary second. Event cold and hot "
        "changes are signed, so a negative value shows lower occupied exposure than baseline.", "",
        "| Household | Baseline / quota (kWh) | Actions | Wet / heat savings (kWh), coordinated; voluntary | "
        "Deficit (kWh) | Δ cold / hot (K·h), coordinated; voluntary | Chore delay (min) |",
        "| --- | ---: | --- | --- | --- | --- | ---: |",
    ])

    def value(row, field, decimals=2):
        amount = row.get(field)
        return "—" if amount is None else f"{amount:.{decimals}f}"

    def pair(row, arm, fields):
        return " / ".join(value(row, f"{arm}_{field}") for field in fields)

    for row in rows:
        mode_names = {"none": "none", "wet": "wet", "heat": "heat", "wet_and_heat": "wet + heat",
                      "not_applicable": "n/a"}
        wet_heat = ("private_wet_reduction_kwh", "hvac_electric_reduction_kwh")
        cold_hot = ("event_added_occupied_cold_kh", "event_added_occupied_hot_kh")
        lines.append("| " + " | ".join([
            row["household_id"], f"{value(row, 'gross_baseline_kwh')} / {value(row, 'target_kwh')}",
            f"{mode_names[row['target_mode']]} / {mode_names[row['voluntary_mode']]}",
            f"{pair(row, 'target', wet_heat)}; {pair(row, 'voluntary', wet_heat)}",
            f"{value(row, 'target_deficit_kwh')} / {value(row, 'voluntary_deficit_kwh')}",
            f"{pair(row, 'target', cold_hot)}; {pair(row, 'voluntary', cold_hot)}",
            f"{value(row, 'target_total_chores_completion_delay_min', 0)} / "
            f"{value(row, 'voluntary_total_chores_completion_delay_min', 0)}",
        ]) + " |")
    lines.append("")
    lines.extend([
        "## How to read the comparison", "",
        "The gross private meter sums the replayed non-HVAC electricity and accountable HVAC electricity. "
        "A known non-electric heating source contributes zero to the modeled HVAC electric channel. "
        "Shared wet electricity is outside the household meter and is tabulated in the detailed output. "
        "Wet savings are changes in the private non-HVAC channel from shifting modeled cycles. The HVAC "
        "channel includes the thermal effect of changed appliance gains. The detailed results include "
        "matched wet-only and thermal-only simulations and their joint interaction.", "",
        "The coordinated arm tests eligible appliance subsets and discrete thermostat options, including "
        "no action and combinations. A feasible quota match is preferred. Among matches, selection "
        "minimizes the sum of positive changes in occupied cold and hot degree-hours over the event "
        "and 72-hour recovery, then total chore "
        "completion delay, then the number of actions, then electric overshoot. If the quota is "
        "unreachable, selection first maximizes positive service before applying the same burden "
        "criteria. Stable option IDs break residual ties. The candidate frontier compares event service, "
        "additional occupied discomfort, delay and recovery increment as separate dimensions. "
        "The coordinated choice uses simulated behavior and recovery outcomes. Its attainment is "
        "a retrospective bound for the replayed households, date and modeled action menu.", "",
        "A linked wet cycle chain counts once, with delay measured at final completion. Occupied cold "
        "and hot degree-hours integrate temperature outside the replay's comfort band over occupied "
        "time. The detailed file records each arm's absolute exposure, paired change and longest "
        "continuous occupied exposure. A household with size N and binary occupied exposure D has "
        "person-exposure bounds D to N×D and per-capita bounds D/N to D, given a common modeled "
        "household temperature. The same occupancy limitation gives bounds on the fraction of persons "
        "home. Household occupied time and person occupancy are separate measures.", "",
        "## Result files", "",
        "- `households.csv` gives the 16-row target and voluntary comparison. Empty cells denote unavailable quantities.",
        "- `arm_details.csv` gives private and shared meter components, action details, and comfort for each arm.",
        "- `candidate_menu.csv` gives modeled options, isolated and joint effects, and the candidate frontier.",
        "- `hourly_pairs.csv` gives paired meter components from 15 January at 17:00 to 18 January at 22:00 CET.",
        "- `manifest.json` records the event windows, target fraction, cohort and input/output fingerprints.",
        "",
    ])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--appliance-dir", required=True, type=Path)
    parser.add_argument("--thermal-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    run(args.appliance_dir, args.thermal_dir, args.output_dir)


if __name__ == "__main__":
    main()
