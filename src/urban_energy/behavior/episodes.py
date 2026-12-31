"""Append-only evening facts derived from committed controls and linear thermal paths."""

from __future__ import annotations

import itertools
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..comfort.evaluator import ComfortSegment
from ..contracts import (
    ActionOutcome,
    ActionType,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
)

START, RELEASE, END = 17 * 3600, 19 * 3600, 23 * 3600


class Chore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deferred_device: Literal["washer", "dryer", "dishwasher"]
    defer_minutes: int = Field(ge=0)
    actual_finish_time: str | None
    unfinished_at_bedtime: bool


class Episode(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["episode.v1"] = "episode.v1"
    evening: date
    person_id: str
    household_id: str
    offered_delta_K: float | None = None
    resident_action: str | None = None
    accepted_delta_K: float | None = None
    applied_delta_K: float | None = None
    rejected_or_clipped_actions: list[dict] = Field(default_factory=list)
    min_temp_C: float
    min_temp_time: str
    usual_evening_temp_C: float | None = None
    minutes_below_comfort: float = 0.0
    occupied_cold_degree_hours: float = 0.0
    recovery_minutes_after_1900: float | None = None
    recovery_status: Literal["observed", "right_censored_at_2300", "never_below_band"] = (
        "never_below_band"
    )
    chores: list[Chore] = Field(default_factory=list)

    def summary(self) -> str:
        parts = []
        if self.offered_delta_K is not None:
            parts.append(f"Yesterday the offer was up to {self.offered_delta_K:g}°C.")
        if self.accepted_delta_K is not None:
            parts.append(f"You accepted a {self.accepted_delta_K:g}°C reduction.")
        if self.resident_action in ("decline_dr", "withdraw_dr", "hold"):
            parts.append(
                {
                    "decline_dr": "You declined.",
                    "withdraw_dr": "You withdrew.",
                    "hold": "You kept the current controls.",
                }[self.resident_action]
            )
        if self.applied_delta_K is not None:
            parts.append(f"The applied reduction was {self.applied_delta_K:g}°C.")
        if self.rejected_or_clipped_actions:
            parts.append(f"{len(self.rejected_or_clipped_actions)} requests were rejected or clipped.")
        usual = (
            f", compared with its usual {self.usual_evening_temp_C:.1f}°C at that time"
            if self.usual_evening_temp_C is not None
            else ""
        )
        parts.append(f"The room reached {self.min_temp_C:.1f}°C at {self.min_temp_time}{usual}.")
        parts.append(
            f"You spent {self.minutes_below_comfort:.1f} occupied minutes below your comfort band."
        )
        if self.recovery_status == "observed":
            parts.append(
                f"The room returned to the band {self.recovery_minutes_after_1900:g} minutes after 19:00."
            )
        elif self.recovery_status == "right_censored_at_2300":
            parts.append("No sustained return was observed by 23:00.")
        else:
            parts.append("The room did not fall below the band.")
        for chore in self.chores:
            fact = (
                "was unfinished at bedtime"
                if chore.unfinished_at_bedtime
                else f"finished at {chore.actual_finish_time}"
            )
            parts.append(f"The {chore.deferred_device} {fact}.")
        return " ".join(parts)


class _Evening(BaseModel):
    episode: Episode
    in_band_since: float | None = None
    baseline_C: float | None = None

    def integrate(self, seg: ComfortSegment, person: PersonObservation, usual: dict) -> None:
        e = self.episode
        start = seg.local_start_s
        if start is None or start >= END or start + seg.dt_s <= START:
            return
        low, high = person.comfort_reference.low_C, person.comfort_reference.high_C
        present = seg.persons_present.get(e.person_id, seg.household_occupied) is not False
        slope = (seg.t_end_C - seg.t_start_C) / seg.dt_s
        a, b = max(float(START), start), min(float(END), start + seg.dt_s)
        breaks = {a, b}
        if a < RELEASE < b:
            breaks.add(RELEASE)
        if slope:
            for target in (low, high):
                crossing = start + (target - seg.t_start_C) / slope
                if a < crossing < b:
                    breaks.add(crossing)
        points = sorted(breaks)
        for left, right in itertools.pairwise(points):
            x = seg.t_start_C + slope * (left - start)
            y = seg.t_start_C + slope * (right - start)
            if not e.min_temp_time or min(x, y) < e.min_temp_C:
                when = int(left if x <= y else right)
                e.min_temp_C = min(x, y)
                e.min_temp_time = f"{when // 3600:02d}:{when // 60 % 60:02d}"
                e.usual_evening_temp_C = usual_at(usual, person, when // 3600)
            mid = (x + y) / 2
            if mid < low:
                if present:
                    e.minutes_below_comfort += (right - left) / 60
                    e.occupied_cold_degree_hours += (low - mid) * (right - left) / 3600
                if e.recovery_status == "never_below_band":
                    e.recovery_status = "right_censored_at_2300"
            if left < RELEASE or not low <= mid <= high:
                self.in_band_since = None
            elif e.recovery_status == "right_censored_at_2300":
                if self.in_band_since is None:
                    self.in_band_since = left
                if right - self.in_band_since >= 900 - 1e-7:
                    e.recovery_status = "observed"
                    e.recovery_minutes_after_1900 = (self.in_band_since - RELEASE) / 60


def usual_at(usual: dict, p: PersonObservation, hour: int) -> float | None:
    value = usual.get(p.person_id, usual.get(p.household_id))
    if isinstance(value, dict):
        value = value.get(str(hour), value.get(hour))
    return float(value) if value is not None else None


class EpisodeMemoryStore:
    """One in-progress accumulator and the last committed evening per person."""

    def __init__(self, path: Path, usual: dict | None = None):
        self.path = path
        self.usual = usual or {}
        self.pending: dict[str, _Evening] = {}
        self.latest: dict[str, Episode] = {}
        self._committed: dict[tuple[date, str], str] = {}
        if path.is_file():
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    saved = Episode.model_validate_json(line)
                    self._remember(saved)
                    self.latest[saved.person_id] = saved

    def _remember(self, episode: Episode) -> bool:
        """Deduplicate an already committed close after a checkpoint restart."""
        from hashlib import sha256

        key = (episode.evening, episode.person_id)
        fingerprint = sha256(episode.model_dump_json().encode()).hexdigest()
        if key in self._committed:
            if self._committed[key] != fingerprint:
                raise ValueError("Conflicting append to immutable episode history")
            return False
        self._committed[key] = fingerprint
        return True

    def previous(self, pid: str, today: date) -> Episode | None:
        e = self.latest.get(pid)
        return e if e and e.evening == today - timedelta(days=1) else None

    def commit(
        self,
        day: date,
        people: list[PersonObservation],
        segments: list[ComfortSegment],
        outcomes: list[ActionOutcome],
        chores: dict[str, list[Chore]] | None = None,
    ) -> None:
        by_home: dict[str, list[ComfortSegment]] = {}
        for seg in segments:
            if (
                seg.local_start_s is not None
                and seg.local_start_s < END
                and seg.local_start_s + seg.dt_s > START
            ):
                by_home.setdefault(seg.household_id, []).append(seg)
        if not by_home:
            return
        by_pid: dict[str, list[ActionOutcome]] = {}
        for o in outcomes:
            by_pid.setdefault(o.requested_action.person_id, []).append(o)
        closed = []
        for p in people:
            pid, hid = p.person_id, p.household_id
            path = by_home.get(hid)
            if not path:
                continue
            if pid not in self.pending:
                self.pending[pid] = _Evening(
                    episode=Episode(
                        evening=day,
                        person_id=pid,
                        household_id=hid,
                        min_temp_C=path[0].t_start_C,
                        min_temp_time="",
                    )
                )
            acc = self.pending[pid]
            e = acc.episode
            event = p.dr_event
            if event and event.status in ("offered", "accepted"):
                e.offered_delta_K = (
                    abs(event.offered_delta_K) if event.offered_delta_K is not None else None
                )
            # Protocol confirmations precede the associated device receipts.
            for o in sorted(
                by_pid.get(pid, []), key=lambda v: v.requested_action.policy_kind == PolicyKind.DR_SESSION
            ):
                d = o.requested_action
                if o.status in (OutcomeStatus.REJECTED, OutcomeStatus.CLIPPED):
                    e.rejected_or_clipped_actions.append(
                        {
                            "action_type": d.action_type.value,
                            "status": o.status.value,
                            "reason_code": o.reason_code,
                        }
                    )
                if d.policy_kind != PolicyKind.DR_SESSION:
                    if (
                        d.action_type
                        in (ActionType.ACCEPT_DR, ActionType.DECLINE_DR, ActionType.WITHDRAW_DR)
                        or not e.resident_action
                    ):
                        e.resident_action = d.action_type.value
                    if d.action_type == ActionType.ACCEPT_DR and o.status == OutcomeStatus.ACCEPTED:
                        e.accepted_delta_K = o.validated_action.value if o.validated_action else None
                        acc.baseline_C = p.requested_setpoint_C
                elif (
                    d.reason_code == "dr_participation"
                    and o.applied_action is not None
                    and o.applied_action.room_target_C is not None
                    and acc.baseline_C is not None
                    and e.applied_delta_K is None
                ):
                    e.applied_delta_K = abs(acc.baseline_C - o.applied_action.room_target_C)
            for seg in path:
                acc.integrate(seg, p, self.usual)
            if chores:
                e.chores.extend(chores.get(pid, []))
            if (path[-1].local_start_s or 0) + path[-1].dt_s >= END - 1e-7:
                closed.append(e)
        if closed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                for e in sorted(closed, key=lambda v: (v.household_id, v.person_id)):
                    if self._remember(e):
                        stream.write(e.model_dump_json() + "\n")
                    self.latest[e.person_id] = e
                    del self.pending[e.person_id]

    def snapshot(self) -> dict:
        return {
            key: {k: v.model_dump(mode="json") for k, v in values.items()}
            for key, values in (("pending", self.pending), ("latest", self.latest))
        }

    def restore(self, state: dict) -> None:
        self.pending = {k: _Evening.model_validate(v) for k, v in state["pending"].items()}
        self.latest = {k: Episode.model_validate(v) for k, v in state["latest"].items()}
