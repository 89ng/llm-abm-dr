"""Deterministic ``scripted_feedback`` ResidentPolicy (test/demonstration).

Implements the full ``contracts.ResidentPolicy`` path (advance / decide /
ingest_feedback / snapshot / restore) with simple, declared rules:

- cold discomfort (T < comfort_low_C) -> bounded ``request_local_setpoint``
  (+step_K); hot discomfort (T > comfort_high_C) -> -step_K; requests respect
  [target_min_C, target_max_C], a per-person ``cooldown_s`` and a
  ``response_delay_s`` of sustained discomfort before acting;
- a DR offer is answered exactly once per event (accept when the offered
  delta <= ``dr_tolerance_K``, else decline); sustained discomfort during an
  accepted DR event produces ``withdraw_dr``;
- request_ids are deterministic (person + logical decision counter) so a
  transport-level retry resolves as ``duplicate`` -- actions are idempotent.

All timing is simulation time.  This is a test policy; M4's
``survey_feedback_v0`` implements the same protocol with survey
parameterization -- the composed run swaps only the policy object.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from ..contracts import (
    CONTRACT_VERSION,
    ActionType,
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    FeedbackBatch,
    ObservationBatch,
    OutcomeStatus,
    PolicyKind,
)


@dataclass
class PersonConfig:
    T_pref_C: float = 21.0
    comfort_low_C: float = 19.0
    comfort_high_C: float = 23.0
    step_K: float = 0.5
    target_min_C: float = 15.0
    target_max_C: float = 26.0
    response_delay_s: int = 600        # sustained discomfort before acting
    cooldown_s: int = 900
    dr_tolerance_K: float = 2.0
    dr_withdraw_discomfort_s: int = 1800


@dataclass
class PersonState:
    current_target_C: float
    discomfort_since_s: int | None = None
    cooldown_until_s: int = 0
    pending_until_s: int | None = None
    decision_seq: int = 0
    last_request_id: str | None = None
    dr_answered: set = field(default_factory=set)   # event_ids
    dr_accepted: set = field(default_factory=set)
    dr_discomfort_s: int = 0


class ScriptedFeedbackPolicy:
    """Deterministic closed-loop test policy (``scripted_feedback``)."""

    policy_kind = PolicyKind.SCRIPTED_FEEDBACK

    def __init__(self, configs: dict[str, PersonConfig] | None = None,
                 default: PersonConfig | None = None) -> None:
        self.configs = configs or {}
        self.default = default or PersonConfig()
        self._states: dict[str, PersonState] = {}
        self._rng = random.Random(0)
        self._due: list[str] = []
        self._last_reasons: dict[str, list[str]] = {}
        self._run_id = "uninitialized"

    def _cfg(self, person_id: str) -> PersonConfig:
        return self.configs.get(person_id, self.default)

    def _state(self, person_id: str, target: float) -> PersonState:
        if person_id not in self._states:
            self._states[person_id] = PersonState(current_target_C=target)
        return self._states[person_id]

    # -- ResidentPolicy ----------------------------------------------------
    def reset(self, profiles: Any = None, seed_spec: Any = None) -> None:
        self._states = {}
        seed = getattr(seed_spec, "base_seed", None) or (
            seed_spec.get("base_seed") if isinstance(seed_spec, dict) else 0)
        self._rng = random.Random(seed or 0)
        if profiles:
            plist = (profiles.get("persons") if isinstance(profiles, dict)
                     else getattr(profiles, "persons", None) or profiles)
            for p in plist:
                pid = p.get("person_id") if isinstance(p, dict) else p.person_id
                tgt = p.get("initial_target_C") if isinstance(p, dict) else \
                    getattr(p, "initial_target_C", None)
                t_pref = p.get("T_pref_C") if isinstance(p, dict) else \
                    getattr(p, "T_pref_C", None)
                self._states[pid] = PersonState(
                    current_target_C=float(
                        tgt if tgt is not None
                        else (t_pref if t_pref is not None
                              else self._cfg(pid).T_pref_C)))

    def advance(self, observations: ObservationBatch) -> DecisionSchedule:
        self._run_id = observations.run_id
        due: list[str] = []
        reasons: dict[str, list[str]] = {}
        now = observations.elapsed_s
        for po in observations.persons:
            cfg = self._cfg(po.person_id)
            cur = po.current_applied_control
            st = self._state(
                po.person_id,
                cur.room_target_C if cur and cur.room_target_C is not None
                else cfg.T_pref_C)
            rs: list[str] = []
            T = po.indoor_temperature_C
            if T is not None:
                cold = T < po.comfort_reference.low_C
                hot = T > po.comfort_reference.high_C
                if cold or hot:
                    if st.discomfort_since_s is None:
                        st.discomfort_since_s = now
                    elif (now - st.discomfort_since_s >= cfg.response_delay_s
                            and now >= st.cooldown_until_s
                            and st.pending_until_s is None):
                        rs.append("cold_discomfort" if cold
                                  else "hot_discomfort")
                else:
                    st.discomfort_since_s = None
                    st.pending_until_s = None
            if po.dr_event and po.dr_event.event_id:
                ev = po.dr_event.event_id
                if (po.dr_event.status == "offered"
                        and ev not in st.dr_answered):
                    rs.append("dr_offer")
                elif ev in st.dr_accepted:
                    disc = (po.comfort_state.continuous_discomfort_s
                            if po.comfort_state else 0)
                    if disc >= cfg.dr_withdraw_discomfort_s:
                        rs.append("dr_withdraw_discomfort")
            if rs:
                due.append(po.person_id)
                reasons[po.person_id] = rs
        self._due = due
        self._last_reasons = reasons
        return DecisionSchedule(due_person_ids=due, next_due_s=None,
                                reason_codes=reasons)

    async def decide(self, observations: ObservationBatch) -> DecisionBatch:
        decisions: list[Decision] = []
        now = observations.elapsed_s
        for po in observations.persons:
            if po.person_id not in self._due:
                continue
            cfg = self._cfg(po.person_id)
            st = self._states[po.person_id]
            reasons = self._last_reasons.get(po.person_id, [])
            T = po.indoor_temperature_C
            if po.dr_event and po.dr_event.event_id and \
                    "dr_offer" in reasons:
                ev = po.dr_event.event_id
                offered = po.dr_event.offered_delta_K or 0.0
                accept = offered <= cfg.dr_tolerance_K
                st.dr_answered.add(ev)
                if accept:
                    st.dr_accepted.add(ev)
                    st.current_target_C = (
                        po.dr_event.target_setpoint_C
                        if po.dr_event.target_setpoint_C is not None
                        else st.current_target_C - offered)
                decisions.append(self._mk(
                    po, st, ActionType.ACCEPT_DR if accept
                    else ActionType.DECLINE_DR, now,
                    value=None, unit=None,
                    reason_code="dr_accept_within_tolerance" if accept
                    else "dr_exceeds_tolerance"))
                continue
            if po.dr_event and "dr_withdraw_discomfort" in reasons:
                ev = po.dr_event.event_id
                st.dr_accepted.discard(ev)
                st.current_target_C = min(
                    cfg.target_max_C,
                    max(cfg.target_min_C, cfg.T_pref_C))
                decisions.append(self._mk(
                    po, st, ActionType.WITHDRAW_DR, now,
                    reason_code="withdraw_due_to_discomfort"))
                decisions.append(self._mk(
                    po, st, ActionType.REQUEST_LOCAL_SETPOINT, now,
                    value=st.current_target_C, unit="degC",
                    reason_code="restore_target_after_withdraw"))
                continue
            if T is None:
                continue
            if T < po.comfort_reference.low_C:
                new = min(cfg.target_max_C, st.current_target_C + cfg.step_K)
            elif T > po.comfort_reference.high_C:
                new = max(cfg.target_min_C, st.current_target_C - cfg.step_K)
            else:
                continue
            st.current_target_C = new
            st.cooldown_until_s = now + cfg.cooldown_s
            st.discomfort_since_s = None
            decisions.append(self._mk(
                po, st, ActionType.REQUEST_LOCAL_SETPOINT, now,
                value=new, unit="degC",
                reason_code="cold_discomfort" if
                T < po.comfort_reference.low_C else "hot_discomfort"))
        return DecisionBatch(
            schema_version=CONTRACT_VERSION, run_id=self._run_id,
            tick_id=observations.tick_id, elapsed_s=observations.elapsed_s,
            snapshot_id=observations.snapshot_id, decisions=decisions)

    def _mk(self, po: Any, st: PersonState, action: ActionType, now: int,
            value: float | None = None, unit: str | None = None,
            reason_code: str = "") -> Decision:
        st.decision_seq += 1
        rid = f"{po.person_id}:d{st.decision_seq:05d}"
        st.last_request_id = rid
        return Decision(
            request_id=rid, person_id=po.person_id,
            household_id=po.household_id, action_type=action,
            requested_value=value, unit=unit,
            effective_from_s=now, valid_until_s=None,
            reason_code=reason_code, policy_kind=self.policy_kind,
            decision_status=DecisionStatus.READY)

    # store reasons between advance() and decide() (same snapshot)
    def ingest_feedback(self, feedback: FeedbackBatch) -> None:
        # sync tracked target with the *applied* control (rejections never
        # count as executed)
        applied = {p.person_id: p.current_applied_control
                   for p in feedback.persons}
        for pid, st in self._states.items():
            ac = applied.get(pid)
            if ac is not None and ac.room_target_C is not None:
                st.current_target_C = ac.room_target_C
        for oc in feedback.action_outcomes:
            pid = oc.requested_action.person_id
            st = self._states.get(pid)
            if st is None:
                continue
            if oc.status == OutcomeStatus.REJECTED:
                # do not assume the request executed; keep a record and let
                # advance() re-due the person after cooldown
                st.cooldown_until_s = max(
                    st.cooldown_until_s,
                    feedback.elapsed_s + self._cfg(pid).cooldown_s)

    def snapshot(self) -> dict:
        return {
            "states": {pid: {
                "current_target_C": s.current_target_C,
                "discomfort_since_s": s.discomfort_since_s,
                "cooldown_until_s": s.cooldown_until_s,
                "pending_until_s": s.pending_until_s,
                "decision_seq": s.decision_seq,
                "dr_answered": sorted(s.dr_answered),
                "dr_accepted": sorted(s.dr_accepted),
                "dr_discomfort_s": s.dr_discomfort_s,
            } for pid, s in self._states.items()},
            "due": list(self._due),
        }

    def restore(self, state: dict) -> None:
        self._states = {}
        for pid, s in state["states"].items():
            self._states[pid] = PersonState(
                current_target_C=s["current_target_C"],
                discomfort_since_s=s["discomfort_since_s"],
                cooldown_until_s=s["cooldown_until_s"],
                pending_until_s=s["pending_until_s"],
                decision_seq=s["decision_seq"],
                dr_answered=set(s["dr_answered"]),
                dr_accepted=set(s["dr_accepted"]),
                dr_discomfort_s=s["dr_discomfort_s"])
        self._due = list(state.get("due", []))
        self._last_reasons = {}
