"""Named peak-event schedule recipes (v2 handoff, group C).

``legacy_single_evening_v1`` reproduces the historical one-event window.
``daily_peak_17_22_v1`` compiles ``event_days`` consecutive daily
17:00-22:00 Europe/Zurich events followed by a 72-hour post-event
observation period. The calendar is compiled with ``zoneinfo`` so DST
transitions are honoured; event identities derive from the calendar
occurrence only (date), never from arm, alpha, equipment scenario or
thermal draw.

The compiled event list is handed to the existing ``wiring["dr_events"]``
execution path — DRSessionManager, arbitration, control ownership and
restoration stay shared. Cross-day state is continuous because the events
live inside one uninterrupted run.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

SCHEDULE_RECIPES = ("legacy_single_evening_v1", "daily_peak_17_22_v1")
PROFILE_SCHEMA = "schedule_profile_v1"
DEFAULT_TZ = "Europe/Zurich"


def _parse_local_midnight(value: str, tz: ZoneInfo) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("evaluation_start must include a UTC offset")
    if (dt.hour, dt.minute, dt.second, dt.microsecond) != (0, 0, 0, 0):
        raise ValueError("evaluation_start must be local midnight")
    # The declared offset must be the offset the IANA zone actually carries
    # on that local date — 2025-01-15T00:00+00:00 is not a Europe/Zurich
    # midnight and must not be silently accepted.
    local = datetime(dt.year, dt.month, dt.day, tzinfo=tz)
    if dt.utcoffset() != local.utcoffset():
        raise ValueError(
            f"evaluation_start offset {dt.utcoffset()} does not match "
            f"{tz} on {dt.date()} (expected {local.utcoffset()})")
    return local


def _integral_param(spec: Mapping[str, Any], key: str, default: int) -> int:
    """Integer calendar parameter (day counts). A non-integral value must
    be rejected — ``int()`` truncation would silently change the declared
    schedule (e.g. event_days=2.9 -> 2)."""
    raw = spec.get(key, default)
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be an integer, got {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be an integer, got {raw!r}")
    if not value.is_integer():
        raise ValueError(
            f"{key}={raw!r} is not integral; calendar day counts must be "
            "whole days (no implicit truncation)")
    return int(value)


def _hour_param(spec: Mapping[str, Any], key: str,
                default: float) -> float:
    """Hour-valued calendar parameter at explicit second precision.
    Fractional hours (17.75 -> 17:45) are supported; values not resolving
    to whole seconds are rejected rather than truncated."""
    raw = spec.get(key, default)
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be a number of hours, got {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number of hours, got {raw!r}")
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite, got {raw!r}")
    seconds = value * 3600
    if abs(seconds - round(seconds)) > 1e-6:
        raise ValueError(
            f"{key}={raw!r} does not resolve to whole seconds; calendar "
            "parameters support explicit second precision only")
    return value


def _fmt_hour(hours: float) -> str:
    total = int(round(hours * 3600)) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}"


def _check_local_time(local: datetime, tz: ZoneInfo, label: str) -> None:
    """Reject nonexistent or ambiguous local wall times (DST edges)."""
    utc = ZoneInfo("UTC")
    if local.fold != 0:
        raise ValueError(f"{label}: ambiguous local time {local} "
                         "(fold=1 is not a supported schedule input)")
    back0 = local.astimezone(utc).astimezone(tz)
    if (back0.hour, back0.minute, back0.day) != \
            (local.hour, local.minute, local.day):
        raise ValueError(f"{label}: nonexistent local time {local} "
                         "(inside a DST spring-forward gap)")
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError(f"{label}: ambiguous local time {local} "
                         "(inside a DST fall-back overlap)")


def compile_schedule(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Compile a named schedule recipe into events, windows and a profile.

    spec keys
    ---------
    recipe                  required
    evaluation_start        ISO local-midnight datetime with offset
    warmup_days             non-negative int
    event_days              daily_peak recipe only (default 7)
    start_hour/end_hour     daily_peak local window (default 17,22)
    offered_delta_K         published offer magnitude (default 2.0)
    direction               "heating" (default)
    evaluation_days         legacy recipe only (default 3)
    event_start_hour        legacy recipe (default 18)
    event_duration_h        legacy recipe (default 2)
    post_event_observation_h daily_peak tail (default 72)
    """
    spec = dict(spec)
    recipe = spec.get("recipe")
    if recipe not in SCHEDULE_RECIPES:
        raise ValueError(f"unknown schedule_recipe {recipe!r}")
    tz = ZoneInfo(spec.get("timezone") or DEFAULT_TZ)
    evaluation_start = _parse_local_midnight(
        str(spec["evaluation_start"]), tz)
    warmup_days = _integral_param(spec, "warmup_days", 0)
    if warmup_days < 0:
        raise ValueError("warmup_days must be non-negative")
    # Local-date arithmetic, not fixed-offset subtraction: a warmup window
    # crossing a DST transition keeps calendar midnights, not 86400s steps.
    calendar_day = evaluation_start.date() - timedelta(days=warmup_days)
    calendar_start = datetime(calendar_day.year, calendar_day.month,
                              calendar_day.day, tzinfo=tz)
    _check_local_time(calendar_start, tz, "calendar_start")
    anchor_utc = calendar_start.astimezone(ZoneInfo("UTC"))

    def to_elapsed(local_dt: datetime) -> int:
        aware = local_dt if local_dt.tzinfo else local_dt.replace(tzinfo=tz)
        return int((aware.astimezone(ZoneInfo("UTC")) - anchor_utc)
                   .total_seconds())

    events: list[dict[str, Any]] = []
    windows: dict[str, list[int]] = {}
    # The warmup span is local-midnight to local-midnight; across a DST
    # transition it is not exactly warmup_days*86400 physical seconds.
    eval_start_s = to_elapsed(evaluation_start)
    if recipe == "legacy_single_evening_v1":
        evaluation_days = _integral_param(spec, "evaluation_days", 3)
        start_hour = _hour_param(spec, "event_start_hour", 18.0)
        duration_h = _hour_param(spec, "event_duration_h", 2.0)
        if evaluation_days < 1 or not (0 <= start_hour < 24) \
                or duration_h <= 0 or start_hour + duration_h > 24 * evaluation_days:
            raise ValueError("legacy event outside evaluation horizon")
        start_local = evaluation_start + timedelta(hours=start_hour)
        end_local = start_local + timedelta(hours=duration_h)
        _check_local_time(start_local, tz, "event_start")
        _check_local_time(end_local, tz, "event_end")
        e, f = to_elapsed(start_local), to_elapsed(end_local)
        events.append(dict(
            event_id="winter-evening-001",
            occurrence_date=start_local.date().isoformat(),
            local_start=start_local.isoformat(),
            local_end=end_local.isoformat(),
            start_s=e, end_s=f,
            offered_delta_K=float(spec.get("offered_delta_K", 2.0)),
            direction=str(spec.get("direction", "heating"))))
        # Local-midnight arithmetic: a multi-day evaluation crossing a DST
        # transition is not evaluation_days*86400 physical seconds.
        end_date = evaluation_start.date() + timedelta(days=evaluation_days)
        eval_end_s = to_elapsed(
            datetime(end_date.year, end_date.month, end_date.day,
                     tzinfo=tz))
        windows = {"evaluation": [eval_start_s, eval_end_s],
                   "pre_event": [eval_start_s, e],
                   "event": [e, f],
                   "recovery": [f, eval_end_s]}
        partitions = ["pre_event", "event", "recovery"]
        schedule_core = {"evaluation_days": evaluation_days,
                         "event_start_hour": start_hour,
                         "event_duration_h": duration_h}
    else:
        days = _integral_param(spec, "event_days", 7)
        start_hour = _hour_param(spec, "start_hour", 17.0)
        end_hour = _hour_param(spec, "end_hour", 22.0)
        tail_h = _hour_param(spec, "post_event_observation_h", 72.0)
        if days < 1 or not (0 <= start_hour < end_hour <= 24) or tail_h < 0:
            raise ValueError("invalid daily_peak schedule parameters")
        if "evaluation_days" in spec:
            # The horizon is derived (day-1 00:00 to last event end + tail);
            # a conflicting caller-supplied evaluation_days must error,
            # never be ignored.
            provided = float(spec["evaluation_days"])
            expected = ((days - 1) * 24 + end_hour + tail_h) / 24
            if abs(provided - expected) > 1e-9:
                raise ValueError(
                    f"evaluation_days={provided} conflicts with the "
                    f"compiled daily_peak horizon {expected} days; remove "
                    "the argument or make it consistent")
        delta = float(spec.get("offered_delta_K", 2.0))
        direction = str(spec.get("direction", "heating"))
        cursor = eval_start_s
        windows["evaluation"] = None  # filled after end is known
        partitions = []
        if True:
            windows["pre_event"] = [eval_start_s, None]  # to first event start
        for i in range(days):
            day = evaluation_start.date() + timedelta(days=i)
            end_day = day if end_hour < 24 else day + timedelta(days=1)
            start_local = datetime(day.year, day.month, day.day,
                                   tzinfo=tz) + timedelta(hours=start_hour)
            end_local = datetime(end_day.year, end_day.month, end_day.day,
                                 tzinfo=tz) + timedelta(hours=end_hour % 24)
            _check_local_time(start_local, tz, f"event_{i+1}_start")
            _check_local_time(end_local, tz, f"event_{i+1}_end")
            e, f = to_elapsed(start_local), to_elapsed(end_local)
            if e <= cursor:
                raise ValueError("compiled events overlap or are unordered")
            if i == 0:
                windows["pre_event"][1] = e
                partitions.append("pre_event")
            else:
                gap = f"gap_{i}"
                windows[gap] = [cursor, e]
                partitions.append(gap)
            name = f"event_{i+1}"
            windows[name] = [e, f]
            partitions.append(name)
            events.append(dict(
                event_id=f"peak-{day.isoformat()}",
                occurrence_date=day.isoformat(),
                local_start=start_local.isoformat(),
                local_end=end_local.isoformat(),
                start_s=e, end_s=f,
                offered_delta_K=delta, direction=direction))
            cursor = f
        last_end = events[-1]["end_s"]
        eval_end_s = last_end + int(round(tail_h * 3600))
        windows["post_recovery"] = [cursor, eval_end_s]
        partitions.append("post_recovery")
        windows["evaluation"] = [eval_start_s, eval_end_s]
        # per-day observation windows follow local midnights, not fixed
        # 86400s steps — a day containing a DST transition is 23/25 hours.
        day_count = 0
        day = evaluation_start.date()
        while True:
            a_local = datetime(day.year, day.month, day.day, tzinfo=tz)
            nxt = day + timedelta(days=1)
            b_local = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
            a = to_elapsed(a_local)
            b = min(eval_end_s, to_elapsed(b_local))
            if a >= eval_end_s:
                break
            day_count += 1
            windows[f"day_{day_count}"] = [a, b]
            day = nxt
        schedule_core = {"event_days": days,
                         "local_window": f"{_fmt_hour(start_hour)}-"
                                         f"{_fmt_hour(end_hour)}",
                         "post_event_observation_h": tail_h}
    # partition integrity: contiguous, non-overlapping coverage of evaluation
    a_eval, b_eval = windows["evaluation"]
    edge = a_eval
    for name in partitions:
        a, b = windows[name]
        if a != edge or b <= a:
            raise ValueError("window partition is not contiguous/non-overlapping")
        edge = b
    if edge != b_eval:
        raise ValueError("window partition does not cover evaluation")
    profile = {
        "schema": PROFILE_SCHEMA,
        "schedule_recipe": recipe,
        "timezone": str(tz),
        "calendar_start": calendar_start.isoformat(),
        "evaluation_start": evaluation_start.isoformat(),
        "warmup_days": warmup_days,
        "event_identity": "calendar occurrence (local date); independent of "
                          "arm/alpha/equipment/thermal draw",
        **schedule_core,
        "events": events,
        "windows": windows,
        "partitions": partitions,
        "evaluation_end_s": b_eval,
        "horizon_s": b_eval,
        "interpretation": {
            "no_dr_arm": "keeps this schedule hash as the matching-window "
                         "definition but injects no offers/participation",
            "state": "cross-day thermal and resident state are continuous "
                     "inside one uninterrupted run",
        },
    }
    return profile


def dr_event_list(profile: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Wiring ``dr_events`` payload (no participant records)."""
    return [dict(event_id=e["event_id"], start_s=e["start_s"],
                 end_s=e["end_s"], offered_delta_K=e["offered_delta_K"],
                 direction=e["direction"])
            for e in profile["events"]]


def schedule_profile_sha256(profile: Mapping[str, Any]) -> str:
    blob = json.dumps(profile, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def write_schedule_profile(profile: Mapping[str, Any],
                           path: str | Path) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(json.dumps(profile, indent=2, sort_keys=True,
                               allow_nan=False).encode("utf-8") + b"\n")
    tmp.replace(path)
    return schedule_profile_sha256(profile)


def load_schedule_profile(path: str | Path,
                          expected_sha256: str | None = None) -> dict:
    profile = json.loads(Path(path).read_text())
    if profile.get("schema") != PROFILE_SCHEMA:
        raise ValueError("schedule profile schema mismatch")
    digest = schedule_profile_sha256(profile)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("frozen schedule profile content changed")
    if profile.get("schedule_recipe") not in SCHEDULE_RECIPES:
        raise ValueError("schedule profile recipe unknown")
    return profile
