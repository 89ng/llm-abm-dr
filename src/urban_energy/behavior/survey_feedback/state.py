"""Serializable dynamic state for survey_feedback_v0 (acceptance B07).

Pure-Python dataclasses so snapshot()/restore() round-trips through JSON
without extra machinery. All timing fields are simulation seconds (elapsed_s).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Pending action kinds
PENDING_COMFORT_SETPOINT = "comfort_setpoint"
PENDING_DR_RESTORE = "dr_restore"
PENDING_DR_REDUCE = "dr_reduce"

# DR status (policy-side; resolver truth arrives via ActionOutcome)
DR_NONE = "none"
DR_OFFERED = "offered"  # seen, decision drawn, awaiting decide/feedback
DR_ACCEPTED = "accepted"
DR_DECLINED = "declined"
DR_WITHDRAWN = "withdrawn"
DR_EXPIRED = "expired"
DR_RECOVERING = "recovering"  # event over, restoring normal target


@dataclass
class PendingAction:
    kind: str  # PENDING_*
    direction: str  # "up" | "down" | "toward" (toward uses target_C)
    due_s: int
    request_id: str
    target_C: float | None = None  # for "toward"
    emitted: bool = False  # decision emitted, awaiting ActionOutcome
    reason_code: str = ""


@dataclass
class DRState:
    event_id: str | None = None
    status: str = DR_NONE
    decision_drawn: bool = False  # acceptance sampled at most once per event
    accepted: bool | None = None
    delta_K: float = 0.0  # held magnitude chosen at accept time
    applied_delta_K: float = 0.0  # delta still in effect after reductions
    baseline_setpoint_C: float | None = None  # request target before the event
    reduce_count: int = 0
    decision_emitted: bool = False
    withdraw_emitted: bool = False
    decision_request_id: str | None = None  # stable across transport retries
    withdraw_request_id: str | None = None
    last_period: str | None = None  # for named period-change reconsideration
    # D12: setpoint direction for this event ("heating" lowers the target,
    # "cooling" raises it); resolved from DRSpec.direction or params default
    direction: str = "heating"


@dataclass
class PersonState:
    person_id: str
    household_id: str

    # tracked request target (updated only on executed/accepted outcomes or
    # initial observation — never assumed applied)
    current_request_C: float | None = None
    last_change_applied_s: int | None = None

    # read-only copies from the shared ComfortEvaluator observation
    activity: str | None = None
    presence: bool | None = None
    cold_excess_K: float = 0.0
    hot_excess_K: float = 0.0
    continuous_discomfort_s: int = 0
    occupied_degree_hours: float = 0.0
    observation_mode: str = "exact_temperature"
    sensation: str | None = None

    # hazard bookkeeping (lambda piecewise-constant between checkpoints)
    last_obs_elapsed_s: int = -1
    lambda_per_h: float = 0.0
    hazard_H: float = 0.0
    hazard_threshold_E: float | None = None
    discomfort_episode_active: bool = False

    pending: PendingAction | None = None
    cooldown_until_s: int = -1

    dr: DRState = field(default_factory=DRState)

    last_outcome_status: str | None = None
    last_outcome_reason: str | None = None
    last_outcome_request_id: str | None = None
    outcome_log: list[dict] = field(default_factory=list)

    decision_seq: int = 0
    last_period: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PersonState":
        d = dict(d)
        if d.get("pending") is not None:
            d["pending"] = PendingAction(**d["pending"])
        if d.get("dr") is not None and not isinstance(d["dr"], DRState):
            d["dr"] = DRState(**d["dr"])
        return cls(**d)


@dataclass
class PolicyState:
    """Whole-policy snapshot payload."""

    policy_name: str
    params: dict[str, Any]
    replicate_id: str
    base_seed: int
    persons: dict[str, dict[str, Any]] = field(default_factory=dict)
    traits: dict[str, dict[str, Any]] = field(default_factory=dict)
    prop: dict[str, dict[str, Any]] = field(default_factory=dict)
    rng: dict[str, Any] = field(default_factory=dict)
    # advance()->decide() hand-off cache: person_id -> ordered due reason
    # codes. It is real state, not scratch: it persists between advance() and
    # decide() (and stale reasons persist after decide until the next
    # advance clears them). A checkpoint taken between advance and decide —
    # or followed by a repeated decide — must reproduce the reasons verbatim
    # or the resumed run diverges from the uninterrupted one.
    due: dict[str, list[str]] = field(default_factory=dict)
    prior_penalties: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PolicyState":
        d = dict(d)
        # Legacy snapshots stored only the sorted due *person ids* in
        # "pending_due"; the reason lists were never recorded and cannot be
        # reconstructed. The field is dropped (advance() repopulates _due on
        # the next tick), so a legacy mid-tick snapshot restores as {} — the
        # same degraded behaviour it always had, never a crash.
        d.pop("pending_due", None)
        return cls(**d)
