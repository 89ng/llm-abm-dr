"""Authoritative shared DR protocol state and companion-control execution.

One ``DRSessionManager`` per run owns every ``(person, event)`` participation
record. Policies only express *intent* (``accept_dr`` / ``decline_dr`` /
``withdraw_dr``); this layer confirms the protocol transition and emits the
single companion ``request_local_setpoint`` that actually moves the target —
which still goes through the normal ActionResolver device path (permission,
capability, bounds, merge).  No strategy emits its own DR companion control.

Layering (M6 DR repair, see docs/progress/DECISIONS.md):

- intent    — the policy's protocol Decision (request_id is its logical
              identity; retries keep it).
- protocol  — participation status confirmed here, projected into every
              Observation/Feedback via ``DRSpec.status`` +
              ``confirmed_*`` / ``control_state`` fields.
- control   — companion Decisions emitted once, with stable request ids
              ``dr:{run}:{event}:{person}:apply|restore``; deduplicated.
- feedback  — protocol results and companion results both surface as
              ActionOutcomes (companion reason_code ``dr_participation`` /
              ``dr_revoke``) so policies never assume unexecuted requests.

Magnitude semantics: ``offered_delta_K`` is a non-negative magnitude; the sign
comes from ``direction`` (``"heating"`` lowers the heating target, ``"cooling"``
raises the cooling target; missing direction defaults to ``"heating"`` —
winter-only closed loop, D12).  The resident's requested magnitude is clamped
to the offered magnitude.  ``target_setpoint_C`` (absolute) is bounded by the
offered magnitude when both are present.

Checkpoint compatibility: participations persist wholesale.  Resuming a
DR-enabled run from a checkpoint that lacks ``dr_sessions`` is refused by the
runner (no silent reinterpretation of pre-repair state).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..contracts.decisions import (
    ActionOutcome,
    Decision,
)
from ..contracts.enums import (
    ActionType,
    DecisionStatus,
    OutcomeStatus,
    PolicyKind,
)
from ..contracts.observation import DRSpec, ObservationBatch

# participation statuses (DRSpec.status projection)
DR_OFFERED = "offered"
DR_ACCEPTED = "accepted"
DR_DECLINED = "declined"
DR_WITHDRAWN = "withdrawn"
DR_EXPIRED = "expired"
TERMINAL_STATUSES = frozenset({DR_DECLINED, DR_WITHDRAWN, DR_EXPIRED})

PROTOCOL_ACTIONS = frozenset(
    {ActionType.ACCEPT_DR, ActionType.DECLINE_DR, ActionType.WITHDRAW_DR}
)

# protocol outcome reason codes
R_ACCEPTED = "dr_accepted"
R_DECLINED = "dr_declined"
R_WITHDRAWN = "dr_withdrawn"
R_DUPLICATE = "dr_duplicate"
R_NOT_OFFERED = "dr_not_offered"
R_EVENT_EXPIRED = "dr_event_expired"
R_OVERLAP = "dr_overlap"
R_NOT_TARGETED = "dr_not_targeted"

# companion control reason codes (REQUEST_LOCAL_SETPOINT)
R_PARTICIPATION = "dr_participation"
R_REVOKE = "dr_revoke"

_EPS = 1e-9
_FAR_FUTURE = 2**62
_LOG_MAX = 64


@dataclass
class Participation:
    """Authoritative per-(person, event) DR protocol+execution record."""

    event_id: str
    person_id: str
    household_id: str
    status: str = DR_OFFERED
    spec: dict = field(default_factory=dict)  # frozen offer snapshot
    # protocol bookkeeping
    settled: dict = field(default_factory=dict)  # action_value -> request_id
    baseline_target_C: float | None = None  # frozen at protocol acceptance
    confirmed_delta_K: float | None = None
    confirmed_target_C: float | None = None
    control_state: str | None = None
    applied_target_C: float | None = None
    restored: bool = False
    first_seen_s: int | None = None
    log: list = field(default_factory=list)

    def note(self, elapsed_s: int, what: str) -> None:
        self.log.append({"elapsed_s": elapsed_s, "event": what})
        if len(self.log) > _LOG_MAX:
            del self.log[: -_LOG_MAX]


def _direction_sign(direction: str | None) -> float:
    d = (direction or "heating").lower()
    if d == "heating":
        return -1.0
    if d in ("cooling", "cold"):
        return 1.0
    raise ValueError(f"unknown DR direction {direction!r}")


class DRSessionManager:
    """Owns DR offers, participation transitions and companion controls."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        # (person_id, event_id) -> Participation
        self.parts: dict[tuple[str, str], Participation] = {}
        # request_id -> stored ActionOutcome (idempotent replay)
        self._by_request: dict[str, ActionOutcome] = {}
        # companion decisions queued for the NEXT decision batch (event-end
        # restores detected during feedback-time sync)
        self._queued: list[Decision] = []

    # ------------------------------------------------------------- sync ---

    def sync(
        self,
        wiring_events: list[dict],
        elapsed_s: int,
        person_ids: list[str],
        person_household: dict[str, str],
        current_targets: dict[str, float | None],
    ) -> None:
        """Advance event-global state to ``elapsed_s``; create/expire
        participations and queue restores. Idempotent for a given time."""
        for raw in wiring_events or []:
            spec = DRSpec.model_validate(raw)
            start = spec.start_s or 0
            end = spec.end_s if spec.end_s is not None else _FAR_FUTURE
            targets = (
                [raw["person_id"]] if raw.get("person_id") else person_ids
            )
            for pid in targets:
                hid = person_household.get(pid)
                if hid is None:
                    continue
                key = (pid, spec.event_id)
                part = self.parts.get(key)
                if part is None:
                    if not (start <= elapsed_s < end):
                        continue  # not yet published / already over
                    part = Participation(
                        event_id=spec.event_id,
                        person_id=pid,
                        household_id=hid,
                        spec=spec.model_dump(mode="json"),
                        first_seen_s=elapsed_s,
                    )
                    part.note(elapsed_s, "offered")
                    self.parts[key] = part
                # window ended -> expire once
                if elapsed_s >= end and part.status not in TERMINAL_STATUSES:
                    was_accepted = part.status == DR_ACCEPTED
                    part.status = DR_EXPIRED
                    part.note(elapsed_s, "expired")
                    if was_accepted:
                        self._queue_restore(part, elapsed_s, current_targets)

    # ---------------------------------------------------- obs projection ---

    def project(self, person_id: str) -> DRSpec | None:
        """Latest participation projected as an authoritative DRSpec."""
        parts = [p for (pid, _), p in self.parts.items() if pid == person_id]
        if not parts:
            return None
        # active first (accepted > offered), then most recent terminal
        rank = {DR_ACCEPTED: 0, DR_OFFERED: 1}
        parts.sort(
            key=lambda p: (
                rank.get(p.status, 2),
                -(p.spec.get("start_s") or 0),
                p.event_id,
            )
        )
        p = parts[0]
        spec = dict(p.spec)
        spec.update(
            status=p.status,
            confirmed_delta_K=p.confirmed_delta_K,
            confirmed_target_setpoint_C=p.confirmed_target_C,
            control_state=p.control_state,
        )
        return DRSpec.model_validate(spec)

    def protocol_capabilities(self, person_id: str) -> list[ActionType]:
        """Phase-valid protocol actions (NOT device capabilities)."""
        out: set[ActionType] = set()
        for (pid, _), p in self.parts.items():
            if pid != person_id:
                continue
            if p.status == DR_OFFERED:
                out |= {ActionType.ACCEPT_DR, ActionType.DECLINE_DR}
            elif p.status == DR_ACCEPTED:
                out.add(ActionType.WITHDRAW_DR)
        return sorted(out, key=lambda a: a.value)

    # --------------------------------------------------- protocol input ---

    def process(
        self,
        decisions: list[Decision],
        obs: ObservationBatch,
        current_targets: dict[str, float | None],
    ) -> tuple[list[Decision], list[ActionOutcome]]:
        """Consume protocol decisions; return (forwarded, protocol_outcomes).

        ``forwarded`` = non-protocol decisions + queued/minted companions
        (they pass through the normal resolver device path)."""
        perms = {
            p.person_id: set(p.control_permissions or [])
            for p in obs.persons
        }
        elapsed = obs.elapsed_s
        forwarded: list[Decision] = list(self._queued)
        self._queued = []
        outcomes: list[ActionOutcome] = []
        for d in decisions:
            if d.action_type not in PROTOCOL_ACTIONS:
                forwarded.append(d)
                continue
            outcome, companion = self._handle_protocol_decision(
                d, perms.get(d.person_id, set()), elapsed, current_targets
            )
            outcomes.append(outcome)
            self._by_request[d.request_id] = outcome
            if companion is not None:
                forwarded.append(companion)
        return forwarded, outcomes

    def _handle_protocol_decision(
        self,
        d: Decision,
        perms: set,
        elapsed: int,
        current_targets: dict[str, float | None],
    ) -> tuple[ActionOutcome, Decision | None]:
        pid, action = d.person_id, d.action_type

        # idempotent replay of the same logical request
        prior = self._by_request.get(d.request_id)
        if prior is not None:
            return prior.model_copy(), None

        # event binding: explicit dr_event_id preferred; otherwise the
        # person's single non-terminal participation.
        part = self._bind(d)
        if part is None:
            return self._reject(d, R_EVENT_EXPIRED), None

        # identity + permission (protocol actions still need permission)
        if action not in perms:
            return self._reject(d, "no_permission"), None

        # settled action re-submitted under a NEW request id -> duplicate
        settled_rid = part.settled.get(action.value)
        if settled_rid is not None:
            stored = self._by_request.get(settled_rid)
            return (
                ActionOutcome(
                    request_id=d.request_id,
                    status=OutcomeStatus.DUPLICATE,
                    reason_code=R_DUPLICATE,
                    requested_action=d,
                ),
                None,
            ) if stored is not None else (
                self._reject(d, R_DUPLICATE), None,
            )

        # phase checks
        ok_phase = (
            (action == ActionType.WITHDRAW_DR and part.status == DR_ACCEPTED)
            or (
                action in (ActionType.ACCEPT_DR, ActionType.DECLINE_DR)
                and part.status == DR_OFFERED
            )
        )
        if not ok_phase:
            return self._reject(d, R_NOT_OFFERED), None

        if action == ActionType.ACCEPT_DR:
            if self._has_other_active(pid, part.event_id):
                part.settled[action.value] = d.request_id
                return self._reject(d, R_OVERLAP), None
            return self._accept(d, part, elapsed, current_targets)
        if action == ActionType.DECLINE_DR:
            part.status = DR_DECLINED
            part.settled[action.value] = d.request_id
            part.note(elapsed, "declined")
            return self._ok(d, R_DECLINED), None
        # withdraw
        part.status = DR_WITHDRAWN
        part.settled[action.value] = d.request_id
        part.note(elapsed, "withdrawn")
        return self._ok(d, R_WITHDRAWN), self._revoke(
            part, elapsed, current_targets
        )

    def _accept(
        self,
        d: Decision,
        part: Participation,
        elapsed: int,
        current_targets: dict[str, float | None],
    ) -> tuple[ActionOutcome, Decision | None]:
        part.status = DR_ACCEPTED
        part.settled[ActionType.ACCEPT_DR.value] = d.request_id
        part.note(elapsed, "accepted")
        spec = part.spec
        offered = spec.get("offered_delta_K")
        offered = abs(offered) if offered is not None else None
        baseline = current_targets.get(part.household_id)
        part.baseline_target_C = baseline

        # resident's tolerated magnitude (unit K) or explicit target (degC)
        req_delta: float | None = None
        if d.requested_value is not None:
            if (d.unit or "K").lower() == "degc" and baseline is not None:
                req_delta = abs(float(d.requested_value) - baseline)
            else:
                req_delta = abs(float(d.requested_value))

        sign = _direction_sign(spec.get("direction"))
        target: float | None = None
        delta: float | None = None
        if spec.get("target_setpoint_C") is not None:
            op_target = float(spec["target_setpoint_C"])
            if baseline is not None:
                bound = min(offered, req_delta) if (
                    offered is not None and req_delta is not None
                ) else (offered or req_delta)
                if bound is not None:
                    diff = op_target - baseline
                    if abs(diff) > bound + _EPS:
                        op_target = baseline + (
                            bound if diff > 0 else -bound
                        )
                delta = abs(op_target - baseline)
                target = op_target
        else:
            delta = req_delta if req_delta is not None else offered
            if offered is not None and delta is not None:
                delta = min(delta, offered)
            if delta is not None and baseline is not None:
                target = baseline + sign * delta

        part.confirmed_delta_K = delta
        part.confirmed_target_C = target
        if target is None or baseline is None:
            # accepted without an effective physical channel spec
            part.control_state = "no_control"
            return self._ok(d, R_ACCEPTED), None
        if abs(target - baseline) <= _EPS:
            part.control_state = "zero_offer"
            return self._ok(d, R_ACCEPTED), None
        part.control_state = "pending"
        return self._ok(d, R_ACCEPTED), self._companion(
            part, target, elapsed, R_PARTICIPATION, "apply", spec
        )

    # --------------------------------------------------------- revocation ---

    def _queue_restore(
        self,
        part: Participation,
        elapsed: int,
        current_targets: dict[str, float | None],
    ) -> None:
        comp = self._revoke(part, elapsed, current_targets)
        if comp is not None:
            self._queued.append(comp)

    def _revoke(
        self,
        part: Participation,
        elapsed: int,
        current_targets: dict[str, float | None],
    ) -> Decision | None:
        """Restore the frozen baseline — only while the DR target is still
        the effective one (a later resident choice is preserved)."""
        baseline = part.baseline_target_C
        confirmed = part.confirmed_target_C
        if baseline is None or confirmed is None or part.restored:
            return None
        current = current_targets.get(part.household_id)
        if current is None or abs(current - confirmed) > _EPS:
            part.control_state = "skipped_target_changed"
            part.note(elapsed, "revoke_skipped_target_changed")
            return None
        part.restored = True
        part.note(elapsed, "revoke_queued")
        return self._companion(
            part, baseline, elapsed, R_REVOKE, "restore", part.spec
        )

    def _companion(
        self,
        part: Participation,
        target_C: float,
        elapsed: int,
        reason: str,
        kind: str,
        spec: dict,
    ) -> Decision:
        end = spec.get("end_s")
        return Decision(
            request_id=f"dr:{self.run_id}:{part.event_id}:{part.person_id}:{kind}",
            person_id=part.person_id,
            household_id=part.household_id,
            action_type=ActionType.REQUEST_LOCAL_SETPOINT,
            requested_value=target_C,
            unit="degC",
            effective_from_s=elapsed,
            valid_until_s=(
                int(end) if end is not None and kind == "apply"
                else elapsed + 3600
            ),
            reason_code=reason,
            note=f"dr_event={part.event_id}",
            policy_kind=PolicyKind.DR_SESSION,
            decision_status=DecisionStatus.READY,
            dr_event_id=part.event_id,
        )

    # ------------------------------------------------------- bookkeeping ---

    def note_outcomes(self, outcomes: list[ActionOutcome]) -> None:
        """Fold companion-control results back into participation state."""
        for o in outcomes:
            ev = getattr(o.requested_action, "dr_event_id", None)
            if not ev or not o.request_id.startswith(f"dr:{self.run_id}:"):
                continue
            part = self.parts.get((o.requested_action.person_id, ev))
            if part is None:
                continue
            executed = o.status in (
                OutcomeStatus.ACCEPTED, OutcomeStatus.CLIPPED
            )
            if o.reason_code == R_REVOKE:
                part.note(0, f"restore_{o.status.value}")
                continue
            if executed:
                part.control_state = "applied"
                if (
                    o.applied_action is not None
                    and o.applied_action.room_target_C is not None
                ):
                    part.applied_target_C = o.applied_action.room_target_C
            elif o.status == OutcomeStatus.DUPLICATE:
                continue
            else:
                part.control_state = (
                    f"failed:{o.reason_code or o.status.value}"
                )

    def trace_record(self) -> dict:
        return {
            f"{pid}|{eid}": {
                "status": p.status,
                "household_id": p.household_id,
                "baseline_target_C": p.baseline_target_C,
                "confirmed_delta_K": p.confirmed_delta_K,
                "confirmed_target_C": p.confirmed_target_C,
                "applied_target_C": p.applied_target_C,
                "control_state": p.control_state,
                "restored": p.restored,
            }
            for (pid, eid), p in sorted(self.parts.items())
        }

    # ------------------------------------------------------------ helpers ---

    def _bind(self, d: Decision) -> Participation | None:
        pid = d.person_id
        if d.dr_event_id:
            return self.parts.get((pid, d.dr_event_id))
        cands = [
            p for (p_pid, _), p in self.parts.items()
            if p_pid == pid and p.status not in TERMINAL_STATUSES
        ]
        if len(cands) == 1:
            return cands[0]
        if cands:
            cands.sort(key=lambda p: p.spec.get("start_s") or 0)
            return cands[0]
        return None

    def _has_other_active(self, pid: str, event_id: str) -> bool:
        return any(
            p.status == DR_ACCEPTED and eid != event_id
            for (p_pid, eid), p in self.parts.items()
            if p_pid == pid
        )

    def _ok(self, d: Decision, reason: str) -> ActionOutcome:
        return ActionOutcome(
            request_id=d.request_id,
            status=OutcomeStatus.ACCEPTED,
            reason_code=reason,
            requested_action=d,
        )

    def _reject(self, d: Decision, reason: str) -> ActionOutcome:
        return ActionOutcome(
            request_id=d.request_id,
            status=OutcomeStatus.REJECTED,
            reason_code=reason,
            requested_action=d,
        )

    # ----------------------------------------------------- checkpoint ---

    def snapshot(self) -> dict:
        return {
            "parts": {
                f"{pid}|{eid}": {
                    "event_id": p.event_id,
                    "person_id": p.person_id,
                    "household_id": p.household_id,
                    "status": p.status,
                    "spec": p.spec,
                    "settled": dict(p.settled),
                    "baseline_target_C": p.baseline_target_C,
                    "confirmed_delta_K": p.confirmed_delta_K,
                    "confirmed_target_C": p.confirmed_target_C,
                    "control_state": p.control_state,
                    "applied_target_C": p.applied_target_C,
                    "restored": p.restored,
                    "first_seen_s": p.first_seen_s,
                    "log": list(p.log),
                }
                for (pid, eid), p in self.parts.items()
            },
            "by_request": {
                rid: o.model_dump(mode="json")
                for rid, o in self._by_request.items()
            },
            "queued": [d.model_dump(mode="json") for d in self._queued],
        }

    def restore(self, state: dict) -> None:
        self.parts = {}
        for key, raw in (state.get("parts") or {}).items():
            p = Participation(
                event_id=raw["event_id"],
                person_id=raw["person_id"],
                household_id=raw["household_id"],
                status=raw["status"],
                spec=dict(raw.get("spec") or {}),
                settled=dict(raw.get("settled") or {}),
                baseline_target_C=raw.get("baseline_target_C"),
                confirmed_delta_K=raw.get("confirmed_delta_K"),
                confirmed_target_C=raw.get("confirmed_target_C"),
                control_state=raw.get("control_state"),
                applied_target_C=raw.get("applied_target_C"),
                restored=bool(raw.get("restored")),
                first_seen_s=raw.get("first_seen_s"),
                log=list(raw.get("log") or []),
            )
            self.parts[(p.person_id, p.event_id)] = p
        self._by_request = {
            rid: ActionOutcome.model_validate(raw)
            for rid, raw in (state.get("by_request") or {}).items()
        }
        self._queued = [
            Decision.model_validate(raw)
            for raw in (state.get("queued") or [])
        ]
