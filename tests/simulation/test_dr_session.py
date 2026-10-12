"""Shared DR protocol layer: per-(person,event) authoritative state,
confirmation vs execution, idempotency, revocation and checkpointing."""
from __future__ import annotations

from urban_energy.contracts.decisions import (
    ActionOutcome,
    Decision,
)
from urban_energy.contracts.enums import (
    ActionType,
    DecisionStatus,
    OutcomeStatus,
    PolicyKind,
)
from urban_energy.contracts.observation import (
    ComfortReference,
    ComfortState,
    ObservationBatch,
    PersonObservation,
)
from urban_energy.simulation.dr_session import (
    DRSessionManager,
)

RUN = "r1"
EVENT = {"event_id": "ev1", "start_s": 100, "end_s": 200,
         "offered_delta_K": 2.0, "status": "offered"}


def _obs(pids=("p1",), elapsed=100, perms=None):
    if perms is None:
        perms = [ActionType.ACCEPT_DR, ActionType.DECLINE_DR,
                 ActionType.WITHDRAW_DR, ActionType.REQUEST_LOCAL_SETPOINT]
    persons = [
        PersonObservation(
            person_id=p, household_id=f"h{i}",
            indoor_temperature_C=20.0,
            comfort_reference=ComfortReference(low_C=19, high_C=24),
            comfort_state=ComfortState(),
            control_permissions=list(perms),
            control_capabilities=[],
        )
        for i, p in enumerate(pids)
    ]
    return ObservationBatch(
        schema_version="0.1", run_id=RUN, tick_id=1,
        elapsed_s=elapsed, snapshot_id=f"{RUN}:1",
        observation_delta_s=0, persons=persons)


def _dec(pid, action, rid, ev="ev1", value=None, unit=None):
    return Decision(
        request_id=rid, person_id=pid, household_id="h0",
        action_type=action, requested_value=value, unit=unit,
        policy_kind=PolicyKind.SURVEY_FEEDBACK_V0,
        decision_status=DecisionStatus.READY,
        dr_event_id=ev)


def _mgr(targets=None, pids=("p1",)):
    m = DRSessionManager(RUN)
    m.sync([EVENT], 100, list(pids), {p: f"h{i}" for i, p in enumerate(pids)},
           targets or {"h0": 20.0})
    return m


def test_accept_confirms_and_mints_single_companion():
    m = _mgr()
    assert ActionType.ACCEPT_DR in m.protocol_capabilities("p1")
    fwd, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "req-a")], _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert outs[0].reason_code == "dr_accepted"
    comps = [d for d in fwd
             if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    assert len(comps) == 1
    c = comps[0]
    assert c.requested_value == 18.0          # baseline 20 - offered 2 (heating)
    assert c.dr_event_id == "ev1"
    assert c.reason_code == "dr_participation"
    assert c.policy_kind == PolicyKind.DR_SESSION
    part = m.parts[("p1", "ev1")]
    assert part.baseline_target_C == 20.0
    assert part.confirmed_delta_K == 2.0
    assert part.confirmed_target_C == 18.0
    spec = m.project("p1")
    assert spec.status == "accepted" and spec.confirmed_target_setpoint_C == 18.0


def test_accept_uses_baseline_not_current_target():
    """The staircase bug: target derives from the frozen baseline once."""
    m = _mgr(targets={"h0": 20.0})
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    # even if called again with a different current target, a second
    # accept is duplicate — no new companion
    fwd, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r2")], _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.DUPLICATE
    assert not [d for d in fwd
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]


def test_resident_delta_clamped_to_offer():
    m = _mgr()
    fwd, _ = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1", value=5.0, unit="K")],
        _obs(), {"h0": 20.0})
    comp = [d for d in fwd
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT][0]
    assert comp.requested_value == 18.0  # offered 2 bounds resident's 5


def test_resident_partial_delta():
    m = _mgr()
    fwd, _ = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1", value=0.5, unit="K")],
        _obs(), {"h0": 20.0})
    comp = [d for d in fwd
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT][0]
    assert comp.requested_value == 19.5


def test_decline_is_terminal_no_control():
    m = _mgr()
    fwd, outs = m.process(
        [_dec("p1", ActionType.DECLINE_DR, "r1")], _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert outs[0].reason_code == "dr_declined"
    assert not fwd
    # a later accept on the declined event is refused, not reconsidered
    _, outs2 = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r2")], _obs(), {"h0": 20.0})
    assert outs2[0].status == OutcomeStatus.REJECTED
    assert outs2[0].reason_code == "dr_not_offered"


def test_request_id_replay_is_idempotent():
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r1")
    _, o1 = m.process([d], _obs(), {"h0": 20.0})
    _, o2 = m.process([d], _obs(), {"h0": 20.0})
    assert o2[0].status == o1[0].status == OutcomeStatus.ACCEPTED


def test_withdraw_restores_baseline():
    m = _mgr()
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    # household now sits at the DR target
    fwd, outs = m.process(
        [_dec("p1", ActionType.WITHDRAW_DR, "r2")], _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert outs[0].reason_code == "dr_withdrawn"
    comp = [d for d in fwd
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT][0]
    assert comp.requested_value == 20.0
    assert comp.reason_code == "dr_revoke"


def test_withdraw_preserves_later_resident_choice():
    m = _mgr()
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    # resident meanwhile set their own target (19) — no force-restore
    fwd, outs = m.process(
        [_dec("p1", ActionType.WITHDRAW_DR, "r2")], _obs(), {"h0": 19.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not [d for d in fwd
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    assert m.parts[("p1", "ev1")].control_state == "skipped_target_changed"


def test_event_end_queues_restore():
    m = _mgr()
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    # next sync past end_s expires the participation + queues restore
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    spec = m.project("p1")
    assert spec.status == "expired"
    fwd, _ = m.process([], _obs(elapsed=200), {"h0": 18.0})
    comp = [d for d in fwd if d.reason_code == "dr_revoke"]
    assert len(comp) == 1 and comp[0].requested_value == 20.0


def test_unanswered_offer_expires_without_control():
    m = _mgr()
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    spec = m.project("p1")
    assert spec.status == "expired"
    fwd, _ = m.process([], _obs(elapsed=200), {"h0": 20.0})
    assert not fwd


def test_overlap_refused():
    m = DRSessionManager(RUN)
    ev2 = dict(EVENT, event_id="ev2")
    m.sync([EVENT, ev2], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    _, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r2", ev="ev2")],
        _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_overlap"


def test_no_permission_rejected():
    m = _mgr()
    _, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1")],
        _obs(perms=[ActionType.DECLINE_DR]), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "no_permission"


def test_unknown_event_rejected():
    m = _mgr()
    _, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="nope")],
        _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_event_expired"


def test_no_control_specified():
    m = DRSessionManager(RUN)
    ev = {"event_id": "ev0", "start_s": 0, "end_s": 999}
    m.sync([ev], 0, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="ev0")],
        _obs(elapsed=0), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not fwd
    assert m.parts[("p1", "ev0")].control_state == "no_control"


def test_zero_offer_no_companion():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, offered_delta_K=0.0)
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not fwd
    assert m.parts[("p1", "ev1")].control_state == "zero_offer"


def test_absolute_target_setpoint_bounded_by_offer():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, target_setpoint_C=14.0)  # wants -6K, offer is 2K
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, _ = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    comp = [d for d in fwd
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT][0]
    assert comp.requested_value == 18.0  # clamped to offered magnitude


def test_companion_outcome_updates_control_state():
    m = _mgr()
    fwd, _ = m.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    comp = [d for d in fwd
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT][0]
    m.note_outcomes([ActionOutcome(
        request_id=comp.request_id, status=OutcomeStatus.REJECTED,
        reason_code="unsupported_action", requested_action=comp)])
    assert m.parts[("p1", "ev1")].control_state == "failed:unsupported_action"


def test_snapshot_restore_roundtrip():
    m = _mgr()
    m.process([_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 20.0})
    snap = m.snapshot()
    m2 = DRSessionManager(RUN)
    m2.restore(snap)
    assert m2.project("p1").status == "accepted"
    # replay of the same request id still idempotent after restore
    fwd2, outs = m2.process(
        [_dec("p1", ActionType.ACCEPT_DR, "r1")], _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not [d for d in fwd2
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
