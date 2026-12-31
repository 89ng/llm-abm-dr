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
- control   — companion Decisions emitted once per attempt, with stable
              request ids ``dr:{run}:{event}:{person}:apply`` /
              ``...:restore:{n}``; deduplicated; they travel in their own
              coordinator batch so an invalid resident batch can never
              poison or consume them.
- feedback  — protocol results and companion results both surface as
              ActionOutcomes (companion reason_code ``dr_participation`` /
              ``dr_revoke``) so policies never assume unexecuted requests.

Batch admission (DR-01): every resident protocol decision is validated
BEFORE any side effect — batch envelope (run/tick/snapshot vs the frozen
observation), ``decision_status==READY``, temporal validity
(effective_from/valid_until), person+household binding, then permission,
event identity and phase.  Temporal/envelope rejections are not recorded
in the replay table, so a legitimate later retry of the same logical
request is re-evaluated; permanent rejections are recorded.

Idempotence (DR-04): each request id stores a logical fingerprint
(person/household/event/action/value/unit).  Same id + same fingerprint
replays the stored outcome; same id + different fingerprint is rejected
``request_id_conflict``.  A settled action re-submitted under a NEW id is
``dr_duplicate`` (event-level idempotence).

Control ownership (DR-03): the manager tracks the last APPLIED setpoint
request id per household.  A restore is emitted only while a DR-owned
companion still owns the household control — the numeric target is
secondary evidence, never the criterion (a resident who re-set the same
number still owns the control).  Restore states: ``pending`` ->
``applied`` (executed) / ``superseded`` (a later choice owns the control)
/ ``failed_transient:*`` (retried next tick with a new attempt id) /
``failed_permanent:*`` (recorded, not retried).

Magnitude semantics: ``offered_delta_K`` is a non-negative magnitude; an
explicit ``0`` is a real bound (zero reduction), not "missing".  The sign
comes from ``direction`` (``"heating"`` lowers, ``"cooling"`` raises;
missing direction defaults to ``"heating"`` — winter loop, D12).  The
resident's requested magnitude is clamped to the offered magnitude.
``target_setpoint_C`` (absolute) is bounded by the offered magnitude when
both are present.

Checkpoint compatibility: participations persist wholesale.  Resuming a
DR-enabled run from a checkpoint that lacks ``dr_sessions`` is refused by
the runner (no silent reinterpretation of pre-repair state).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite

from ..contracts.decisions import (
    ActionOutcome,
    Decision,
    DecisionBatch,
    ValidatedAction,
)
from ..contracts.enums import (
    ActionType,
    DecisionStatus,
    OutcomeStatus,
    PolicyKind,
)
from ..contracts.feasibility import feasible_actions, phase_actions
from ..contracts.observation import DRSpec, ObservationBatch, PersonObservation
from .action_resolver import batch_matches_snapshot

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
R_ID_CONFLICT = "request_id_conflict"
R_BINDING = "binding_mismatch"
R_INVALID_SPEC = "dr_invalid_spec"

# companion control reason codes (REQUEST_LOCAL_SETPOINT)
R_PARTICIPATION = "dr_participation"
R_REVOKE = "dr_revoke"

# restore/apply failures that can self-heal -> retried; anything else is
# permanent for that request (capability/permission/identity problems)
TRANSIENT_REJECTS = frozenset({
    "snapshot_mismatch", "stale_tick", "decision_not_ready",
    "duplicate_request_id", "deferred",
})
PERMANENT_REJECTS = frozenset({
    "no_permission", "unsupported_action", "unknown_person",
    "conflict_lost",
})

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
    clipped: bool = False
    apply_rid: str | None = None  # the apply companion's request id
    # restore bookkeeping (DR-03): emitted -> outcome -> terminal state
    restore_state: str | None = None  # pending|applied|superseded|failed_*
    restore_attempts: int = 0
    restore_rid: str | None = None
    first_seen_s: int | None = None
    log: list = field(default_factory=list)

    @property
    def restored(self) -> bool:
        return self.restore_state == "applied"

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


def _fingerprint(d: Decision) -> tuple:
    """Logical request identity — stable across transport/retry metadata.

    Envelope fields (run/tick/snapshot), effective/valid times and the
    request id itself are deliberately NOT part of the fingerprint: they
    belong to the delivery instance, not the logical request (DR-04).
    """
    return (
        d.person_id,
        d.household_id,
        d.dr_event_id,
        d.action_type.value,
        d.requested_value,
        d.unit,
    )


class DRSessionManager:
    """Owns DR offers, participation transitions and companion controls."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        # (person_id, event_id) -> Participation
        self.parts: dict[tuple[str, str], Participation] = {}
        # request_id -> {"fp": tuple, "outcome": ActionOutcome}
        self._by_request: dict[str, dict] = {}
        # companion decisions queued for the NEXT coordinator batch
        # (event-end restores detected during feedback-time sync)
        self._queued: list[Decision] = []
        # household_id -> request_id of the last APPLIED setpoint — the
        # control-ownership record (DR-03). Numeric equality is evidence,
        # never the criterion.
        self._hh_owner: dict[str, str] = {}

    # ------------------------------------------------------------- sync ---

    def sync(
        self,
        wiring_events: list[dict],
        elapsed_s: int,
        person_ids: list[str],
        person_household: dict[str, str],
        current_targets: dict[str, float | None],
        eligible: set[str] | None = None,
    ) -> None:
        """Advance event-global state to ``elapsed_s``; create/expire
        participations, queue restores, retry failed restores.
        Idempotent for a given time."""
        for raw in wiring_events or []:
            spec = DRSpec.model_validate(raw)
            if spec.offered_delta_K is not None:
                if not isfinite(spec.offered_delta_K):
                    raise ValueError("Offer magnitude must be finite")
                spec.offered_delta_K = abs(spec.offered_delta_K)
                spec.direction = spec.direction or "heating"
            start = spec.start_s or 0
            end = spec.end_s if spec.end_s is not None else _FAR_FUTURE
            targets = (
                [raw["person_id"]] if raw.get("person_id") else person_ids
            )
            for pid in targets:
                hid = person_household.get(pid)
                if hid is None or (eligible is not None and pid not in eligible):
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
                        comp = self._maybe_revoke(part, elapsed_s)
                        if comp is not None:
                            self._queued.append(comp)
        # retry restores that failed transiently (a failed batch never
        # consumes the restore task — DR-03 case 3)
        for part in self.parts.values():
            rs = part.restore_state
            if rs is not None and rs.startswith("failed_transient"):
                comp = self._maybe_revoke(part, elapsed_s)
                if comp is not None:
                    self._queued.append(comp)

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
            restore_state=p.restore_state,
        )
        return DRSpec.model_validate(spec)

    def protocol_capabilities(self, person_id: str) -> list[ActionType]:
        """Phase-valid protocol actions (NOT device capabilities)."""
        out: set[ActionType] = set()
        for (pid, _), p in self.parts.items():
            if pid != person_id:
                continue
            out.update(phase_actions(p.status))
        return sorted(out, key=lambda a: a.value)

    # --------------------------------------------------- protocol input ---

    def process(
        self,
        batch: DecisionBatch,
        obs: ObservationBatch,
        current_targets: dict[str, float | None],
    ) -> tuple[list[Decision], list[Decision], list[ActionOutcome]]:
        """Consume resident protocol decisions; return
        ``(resident_forwarded, companions, protocol_outcomes)``.

        Admission checks run BEFORE any side effect: an invalid batch or
        decision cannot confirm participation, mint controls or consume
        the restore queue (DR-01).  Companions travel separately so they
        always carry a correct, traceable coordinator batch identity.
        """
        obs_by_person = {p.person_id: p for p in obs.persons}
        # shared single admission rule — identical to runner + resolver
        env_ok = batch_matches_snapshot(batch, obs)
        elapsed = obs.elapsed_s
        forwarded: list[Decision] = []
        companions: list[Decision] = list(self._queued)
        self._queued = []
        outcomes: list[ActionOutcome] = []
        for d in batch.decisions:
            if d.action_type not in PROTOCOL_ACTIONS:
                forwarded.append(d)
                continue
            # not a ready submission: the resolver's own bookkeeping
            # (decision_not_ready) covers it — never consumed here
            if d.decision_status != DecisionStatus.READY:
                forwarded.append(d)
                continue
            outcome, companion = self._admit(
                d, batch_env_ok=env_ok, obs_by_person=obs_by_person,
                elapsed=elapsed, current_targets=current_targets)
            if outcome is not None:
                outcomes.append(outcome)
            if companion is not None:
                companions.append(companion)
        return forwarded, companions, outcomes

    def _admit(
        self,
        d: Decision,
        batch_env_ok: bool,
        obs_by_person: dict,
        elapsed: int,
        current_targets: dict[str, float | None],
    ) -> tuple[ActionOutcome | None, Decision | None]:
        """Validate one protocol decision BEFORE any side effect, then
        dispatch. Returns (outcome, companion)."""
        # 1) batch envelope vs frozen observation — a foreign batch can
        #    never produce protocol side effects (crossrun probe)
        if not batch_env_ok:
            return self._reject(d, "snapshot_mismatch", store=False), None

        # 2) idempotent replay / identity conflict (DR-04/DR-R2-03) —
        #    BEFORE person/binding so a corrupt re-submission under a
        #    confirmed request id can never overwrite the stored record;
        #    the conflict reject itself is never stored either
        fp = _fingerprint(d)
        rec = self._by_request.get(d.request_id)
        if rec is not None:
            if tuple(rec["fp"]) == fp:
                return rec["outcome"].model_copy(), None
            return self._reject(d, R_ID_CONFLICT, store=False), None

        # 3) person + household binding — identity failures never mint a
        #    request record, so a later legal submission under the same
        #    (previously misused) id is still evaluated fresh
        person_obs = obs_by_person.get(d.person_id)
        if person_obs is None:
            return self._reject(d, "unknown_person", store=False), None
        if d.household_id != person_obs.household_id:
            return self._reject(d, R_BINDING, store=False), None

        # 4) temporal validity (instance-level; never stored — a legal
        #    retry of the same logical request re-evaluates cleanly).
        #    Future-dated requests are rejected, never re-dated to now
        #    (DR-R2-02); when due, the same submission evaluates again.
        if (d.effective_from_s is not None
                and d.effective_from_s < elapsed):
            return self._reject(d, "stale_tick", store=False), None
        if (d.effective_from_s is not None
                and d.effective_from_s > elapsed):
            return self._reject(d, "not_yet_effective", store=False), None
        if (d.valid_until_s is not None
                and d.valid_until_s <= elapsed):
            return self._reject(d, "expired_request", store=False), None

        # 5) event identity, permission, phase — state-changing path
        outcome, companion = self._handle_protocol_decision(
            d, person_obs,
            elapsed, current_targets, fp)
        return outcome, companion

    def _handle_protocol_decision(
        self,
        d: Decision,
        person_obs: PersonObservation,
        elapsed: int,
        current_targets: dict[str, float | None],
        fp: tuple,
    ) -> tuple[ActionOutcome | None, Decision | None]:
        pid, action = d.person_id, d.action_type

        part = self._bind(d)
        if part is None:
            return self._reject(d, R_EVENT_EXPIRED), None

        # permission (protocol actions still need it)
        if action not in person_obs.control_permissions or not person_obs.local_heating_authority:
            return self._reject(d, "no_permission"), None

        # settled action re-submitted under a NEW request id -> duplicate
        settled_rid = part.settled.get(action.value)
        if settled_rid is not None:
            return self._reject(
                d, R_DUPLICATE, status=OutcomeStatus.DUPLICATE), None

        # phase checks
        if action not in phase_actions(part.status):
            return self._reject(d, R_NOT_OFFERED), None

        if action not in feasible_actions(person_obs, phase=part.status):
            return self._reject(d, "no_permission"), None
        if action == ActionType.ACCEPT_DR:
            if self._has_other_active(pid, part.event_id):
                return self._reject(d, R_OVERLAP), None
            try:
                return self._accept(d, part, elapsed, current_targets, fp)
            except ValueError:
                # validate-before-commit (DR-R2-02): a malformed spec
                # rejects the request without leaving "accepted" residue
                return self._reject(d, R_INVALID_SPEC), None
        if action == ActionType.DECLINE_DR:
            part.status = DR_DECLINED
            part.settled[action.value] = d.request_id
            part.note(elapsed, "declined")
            return self._ok(d, R_DECLINED, fp), None
        # withdraw
        part.status = DR_WITHDRAWN
        part.settled[action.value] = d.request_id
        part.note(elapsed, "withdrawn")
        comp = self._maybe_revoke(part, elapsed)
        return self._ok(d, R_WITHDRAWN, fp), comp

    def _accept(
        self,
        d: Decision,
        part: Participation,
        elapsed: int,
        current_targets: dict[str, float | None],
        fp: tuple,
    ) -> tuple[ActionOutcome | None, Decision | None]:
        spec = part.spec
        offered = spec.get("offered_delta_K")
        offered = abs(offered) if offered is not None else None
        baseline = current_targets.get(part.household_id)

        # resident's tolerated magnitude (unit K) or explicit target (degC)
        req_delta: float | None = None
        if d.requested_value is not None:
            if not isfinite(d.requested_value) or (d.unit or "K").lower() not in ("k", "degc"):
                raise ValueError("Invalid DR magnitude or unit")
            if (d.unit or "K").lower() == "degc" and baseline is not None:
                req_delta = abs(float(d.requested_value) - baseline)
            else:
                req_delta = abs(float(d.requested_value))

        # effective bound: explicit zero is a REAL bound (DR-05) — never
        # collapse it through ``or``
        if offered is not None and req_delta is not None:
            bound: float | None = min(offered, req_delta)
        elif offered is not None:
            bound = offered
        else:
            bound = req_delta

        # spec validation BEFORE any participation commit (DR-R2-02):
        # direction must resolve; anything else needed for the control
        # math is computed first so a failure leaves zero state
        sign = _direction_sign(spec.get("direction"))

        target: float | None = None
        delta: float | None = None
        if spec.get("target_setpoint_C") is not None:
            op_target = float(spec["target_setpoint_C"])
            if baseline is not None:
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

        # all spec/time/magnitude checks passed — commit the participation
        # atomically: status, settled record, log, frozen baseline and the
        # confirmed values move together (DR-R2-02)
        part.status = DR_ACCEPTED
        part.settled[ActionType.ACCEPT_DR.value] = d.request_id
        part.note(elapsed, "accepted")
        part.baseline_target_C = baseline
        part.confirmed_delta_K = delta
        part.confirmed_target_C = target
        if target is None or baseline is None:
            # accepted without an effective physical channel spec
            part.control_state = "no_control"
            return self._ok(d, R_ACCEPTED, fp), None
        if abs(target - baseline) <= _EPS:
            part.control_state = "zero_offer"
            return self._ok(d, R_ACCEPTED, fp), None
        part.control_state = "pending"
        comp = self._companion(
            part, target, elapsed, R_PARTICIPATION, "apply", spec)
        part.apply_rid = comp.request_id
        return self._ok(d, R_ACCEPTED, fp), comp

    # --------------------------------------------------------- revocation ---

    def _maybe_revoke(
        self,
        part: Participation,
        elapsed: int,
    ) -> Decision | None:
        """Mint a restore companion iff DR still owns the household
        control — decided by the last APPLIED request id, not by numeric
        equality (DR-03).  A resident who re-set the same value owns the
        control: their choice is preserved."""
        if part.restore_state in ("pending", "applied", "superseded"):
            return None
        if part.restore_state is not None and \
                part.restore_state.startswith("failed_permanent"):
            return None
        baseline = part.baseline_target_C
        if baseline is None or part.apply_rid is None:
            return None
        if part.control_state != "applied":
            return None
        owner = self._hh_owner.get(part.household_id)
        if owner != part.apply_rid:
            part.restore_state = "superseded"
            part.note(elapsed, "revoke_skipped_target_changed")
            return None
        # a retry replaces any still-undelivered earlier attempt — two
        # restore companions for the same participation must never reach
        # one arbitration batch (the stale one would lose and mask the
        # executed attempt's outcome)
        prefix = (
            f"dr:{self.run_id}:{part.event_id}:{part.person_id}:restore")
        self._queued = [
            c for c in self._queued
            if not c.request_id.startswith(prefix)]
        part.restore_attempts += 1
        part.restore_state = "pending"
        part.restore_rid = (
            f"dr:{self.run_id}:{part.event_id}:{part.person_id}"
            f":restore:{part.restore_attempts}")
        part.note(elapsed, "revoke_queued")
        return self._companion(
            part, baseline, elapsed, R_REVOKE,
            f"restore:{part.restore_attempts}", part.spec,
            request_id=part.restore_rid)

    def _companion(
        self,
        part: Participation,
        target_C: float,
        elapsed: int,
        reason: str,
        kind: str,
        spec: dict,
        request_id: str | None = None,
    ) -> Decision:
        end = spec.get("end_s")
        return Decision(
            request_id=request_id or
            f"dr:{self.run_id}:{part.event_id}:{part.person_id}:{kind}",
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
        """Fold device results back into participation + ownership state.

        Only REAL execution feedback changes control/restore state: a
        conflict loser never counts as applied (DR-02), and a restore is
        complete only after its companion executed (DR-03).
        """
        for o in outcomes:
            d = o.requested_action
            hid = d.household_id
            executed = o.status in (
                OutcomeStatus.ACCEPTED, OutcomeStatus.CLIPPED)
            # control ownership: last APPLIED setpoint owns the household
            if (d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                    and executed and hid):
                self._hh_owner[hid] = o.request_id

            ev = getattr(d, "dr_event_id", None)
            if not ev or not o.request_id.startswith(f"dr:{self.run_id}:"):
                continue
            part = self.parts.get((d.person_id, ev))
            if part is None:
                continue
            if o.reason_code == R_REVOKE or ":restore:" in o.request_id:
                self._note_restore(part, o, executed)
                continue
            if o.request_id == part.apply_rid:
                self._note_apply(part, o, executed)

    def _note_apply(
        self, part: Participation, o: ActionOutcome, executed: bool
    ) -> None:
        if executed:
            part.control_state = "applied"
            part.clipped = o.status == OutcomeStatus.CLIPPED
            if (o.applied_action is not None
                    and o.applied_action.room_target_C is not None):
                part.applied_target_C = o.applied_action.room_target_C
        elif o.status == OutcomeStatus.DUPLICATE:
            pass  # re-delivery of an already-resolved companion
        else:
            part.control_state = (
                f"failed:{o.reason_code or o.status.value}")

    def _note_restore(
        self, part: Participation, o: ActionOutcome, executed: bool
    ) -> None:
        if executed:
            # any executed restore attempt physically restored the target —
            # even a superseded attempt id is real execution feedback
            part.restore_state = "applied"
            part.note(0, "restore_applied")
            return
        if o.request_id != part.restore_rid:
            return  # stale attempt id — its reject does not move state
        if o.status == OutcomeStatus.DUPLICATE:
            pass
        elif (o.reason_code or "") == "conflict_lost":
            # a resident request won the same tick — their choice stands
            part.restore_state = "superseded"
            part.note(0, "restore_superseded")
        elif (o.reason_code or "") in TRANSIENT_REJECTS:
            part.restore_state = f"failed_transient:{o.reason_code}"
            part.note(0, f"restore_failed_transient:{o.reason_code}")
        else:
            part.restore_state = f"failed_permanent:{o.reason_code}"
            part.note(0, f"restore_failed_permanent:{o.reason_code}")

    def trace_record(self) -> dict:
        return {
            f"{pid}|{eid}": {
                "status": p.status,
                "household_id": p.household_id,
                "offered_delta_K": p.spec.get("offered_delta_K"),
                "clipped": p.clipped,
                "failed": (p.control_state or "").startswith("failed:"),
                "restored": p.restored,
                "accepted_delta_K": p.confirmed_delta_K,
                "applied_delta_K": (abs(p.applied_target_C - p.baseline_target_C)
                                    if p.applied_target_C is not None and p.baseline_target_C is not None
                                    else None),
                "baseline_target_C": p.baseline_target_C,
                "confirmed_delta_K": p.confirmed_delta_K,
                "confirmed_target_C": p.confirmed_target_C,
                "applied_target_C": p.applied_target_C,
                "control_state": p.control_state,
                "restore_state": p.restore_state,
                "restore_attempts": p.restore_attempts,
                "owns_room_target": p.apply_rid is not None
                and self._hh_owner.get(p.household_id) == p.apply_rid,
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

    def _ok(
        self, d: Decision, reason: str, fp: tuple
    ) -> ActionOutcome:
        confirmation = None
        if d.action_type == ActionType.ACCEPT_DR:
            part = self._bind(d)
            if part is not None and part.confirmed_delta_K is not None:
                confirmation = ValidatedAction(action_type=d.action_type, value=part.confirmed_delta_K, unit="K")
        o = ActionOutcome(
            validated_action=confirmation,
            request_id=d.request_id,
            status=OutcomeStatus.ACCEPTED,
            reason_code=reason,
            requested_action=d,
        )
        self._by_request[d.request_id] = {"fp": fp, "outcome": o}
        return o

    def _reject(
        self,
        d: Decision,
        reason: str,
        status: OutcomeStatus = OutcomeStatus.REJECTED,
        store: bool = True,
    ) -> ActionOutcome:
        o = ActionOutcome(
            request_id=d.request_id,
            status=status,
            reason_code=reason,
            requested_action=d,
        )
        if store:
            self._by_request[d.request_id] = {
                "fp": _fingerprint(d), "outcome": o}
        return o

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
                    "apply_rid": p.apply_rid,
                    "clipped": p.clipped,
                    "restore_state": p.restore_state,
                    "restore_attempts": p.restore_attempts,
                    "restore_rid": p.restore_rid,
                    # legacy field kept for older readers
                    "restored": p.restored,
                    "first_seen_s": p.first_seen_s,
                    "log": list(p.log),
                }
                for (pid, eid), p in self.parts.items()
            },
            "by_request": {
                rid: {"fp": list(rec["fp"]),
                      "outcome": rec["outcome"].model_dump(mode="json")}
                for rid, rec in self._by_request.items()
            },
            "queued": [d.model_dump(mode="json") for d in self._queued],
            "hh_owner": dict(self._hh_owner),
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
                apply_rid=raw.get("apply_rid"),
                clipped=raw.get("clipped", False),
                restore_state=(
                    raw.get("restore_state")
                    # legacy migration: restored=True -> applied
                    or ("applied" if raw.get("restored") else None)),
                restore_attempts=int(raw.get("restore_attempts") or 0),
                restore_rid=raw.get("restore_rid"),
                first_seen_s=raw.get("first_seen_s"),
                log=list(raw.get("log") or []),
            )
            # a restore still "pending" across a checkpoint was emitted in
            # an interval whose outcome is lost — conservative re-emit as
            # a transient failure on the next sync (never silently done)
            if p.restore_state == "pending":
                p.restore_state = "failed_transient:resume"
            self.parts[(p.person_id, p.event_id)] = p
        self._by_request = {
            rid: {
                "fp": tuple(rec["fp"]),
                "outcome": ActionOutcome.model_validate(rec["outcome"]),
            }
            for rid, rec in (state.get("by_request") or {}).items()
        }
        self._queued = [
            Decision.model_validate(raw)
            for raw in (state.get("queued") or [])
        ]
        self._hh_owner = dict(state.get("hh_owner") or {})
