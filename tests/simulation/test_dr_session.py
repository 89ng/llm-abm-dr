"""Shared DR protocol layer: per-(person,event) authoritative state,
confirmation vs execution, idempotency, revocation and checkpointing.

DR-01..05 directed cases (Codex counterexamples) live at the bottom:
batch admission before side effects, identity-conflict replays,
ownership-based restore with transient retry, and zero-offer semantics.
"""
from __future__ import annotations

from urban_energy.contracts.decisions import (
    ActionOutcome,
    Decision,
    DecisionBatch,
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


def _obs(pids=("p1",), elapsed=100, perms=None, hids=None):
    if perms is None:
        perms = [ActionType.ACCEPT_DR, ActionType.DECLINE_DR,
                 ActionType.WITHDRAW_DR, ActionType.REQUEST_LOCAL_SETPOINT]
    persons = [
        PersonObservation(
            person_id=p,
            household_id=(hids[i] if hids else f"h{i}"),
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


def _dec(pid, action, rid, ev="ev1", value=None, unit=None,
         hid="h0", status=DecisionStatus.READY, **kw):
    return Decision(
        request_id=rid, person_id=pid, household_id=hid,
        action_type=action, requested_value=value, unit=unit,
        policy_kind=PolicyKind.SURVEY_FEEDBACK_V0,
        decision_status=status, dr_event_id=ev, **kw)


def _proc(m, decs, obs, targets):
    """Run process() through a properly-enveloped DecisionBatch; return
    (resident_fwd + companions, protocol_outcomes) for ergonomics."""
    batch = DecisionBatch(
        schema_version="0.1", run_id=obs.run_id, tick_id=obs.tick_id,
        elapsed_s=obs.elapsed_s, snapshot_id=obs.snapshot_id,
        decisions=list(decs))
    fwd, comps, outs = m.process(batch, obs, targets)
    return fwd + comps, outs


def _apply_ok(m, comp, value=None):
    """Simulate the resolver executing a companion — the ONLY way a
    control/restore state may move to applied."""
    m.note_outcomes([ActionOutcome(
        request_id=comp.request_id, status=OutcomeStatus.ACCEPTED,
        reason_code=comp.reason_code, requested_action=comp,
        applied_action=None)])
    if value is not None:
        # direct owner record (resident-applied setpoints do this via
        # note_outcomes too)
        m._hh_owner[comp.household_id] = comp.request_id


def _mgr(targets=None, pids=("p1",), event=None):
    m = DRSessionManager(RUN)
    m.sync([event or EVENT], 100,
           list(pids), {p: f"h{i}" for i, p in enumerate(pids)},
           targets or {"h0": 20.0})
    return m


def _comp_of(m, decs, obs, targets):
    fwd, outs = _proc(m, decs, obs, targets)
    comps = [d for d in fwd
             if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    return comps, outs


def _accept_with_comp(m, targets=None, rid="r1"):
    comps, outs = _comp_of(
        m, [_dec("p1", ActionType.ACCEPT_DR, rid)],
        _obs(), targets or {"h0": 20.0})
    return (comps[0] if comps else None), outs


def test_accept_confirms_and_mints_single_companion():
    m = _mgr()
    assert ActionType.ACCEPT_DR in m.protocol_capabilities("p1")
    comp, outs = _accept_with_comp(m)
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert outs[0].reason_code == "dr_accepted"
    assert comp is not None
    assert comp.requested_value == 18.0          # baseline 20 - offered 2
    assert comp.dr_event_id == "ev1"
    assert comp.reason_code == "dr_participation"
    assert comp.policy_kind == PolicyKind.DR_SESSION
    part = m.parts[("p1", "ev1")]
    assert part.baseline_target_C == 20.0
    assert part.confirmed_delta_K == 2.0
    assert part.confirmed_target_C == 18.0
    spec = m.project("p1")
    assert spec.status == "accepted" and spec.confirmed_target_setpoint_C == 18.0


def test_accept_uses_baseline_not_current_target():
    """The staircase bug: target derives from the frozen baseline once."""
    m = _mgr(targets={"h0": 20.0})
    _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
          _obs(), {"h0": 20.0})
    _, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r2")],
                    _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.DUPLICATE


def test_second_accept_same_event_is_duplicate():
    m = _mgr()
    _accept_with_comp(m)
    comps, outs = _comp_of(
        m, [_dec("p1", ActionType.ACCEPT_DR, "r2", value=5.0, unit="K")],
        _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.DUPLICATE
    assert not comps


def test_resident_partial_delta():
    m = _mgr()
    comps, _ = _comp_of(
        m, [_dec("p1", ActionType.ACCEPT_DR, "r1", value=0.5, unit="K")],
        _obs(), {"h0": 20.0})
    assert comps[0].requested_value == 19.5


def test_decline_is_terminal_no_control():
    m = _mgr()
    fwd, outs = _proc(m, [_dec("p1", ActionType.DECLINE_DR, "r1")],
                      _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert outs[0].reason_code == "dr_declined"
    assert not fwd
    _, outs2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r2")],
                     _obs(), {"h0": 20.0})
    assert outs2[0].status == OutcomeStatus.REJECTED
    assert outs2[0].reason_code == "dr_not_offered"


def test_request_id_replay_is_idempotent():
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r1")
    _, o1 = _proc(m, [d], _obs(), {"h0": 20.0})
    _, o2 = _proc(m, [d], _obs(), {"h0": 20.0})
    assert o2[0].status == o1[0].status == OutcomeStatus.ACCEPTED


def test_withdraw_restores_baseline():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)  # device actually applied the DR target
    fwd, outs = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                      _obs(), {"h0": 18.0})
    assert outs[0].reason_code == "dr_withdrawn"
    rest = [d for d in fwd if d.reason_code == "dr_revoke"]
    assert rest and rest[0].requested_value == 20.0


def test_withdraw_preserves_later_resident_choice():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    # resident then set their own target — they now own the control
    res = _dec("p1", ActionType.REQUEST_LOCAL_SETPOINT, "res-1",
               value=19.0, unit="degC")
    m.note_outcomes([ActionOutcome(
        request_id="res-1", status=OutcomeStatus.ACCEPTED,
        reason_code="authorized", requested_action=res)])
    fwd, outs = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                      _obs(), {"h0": 19.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not [d for d in fwd if d.reason_code == "dr_revoke"]
    assert m.parts[("p1", "ev1")].restore_state == "superseded"


def test_event_end_queues_restore():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    spec = m.project("p1")
    assert spec.status == "expired"
    fwd, _ = _proc(m, [], _obs(elapsed=200), {"h0": 18.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"]
    assert len(rest) == 1 and rest[0].requested_value == 20.0


def test_unanswered_offer_expires_without_control():
    m = _mgr()
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    assert m.project("p1").status == "expired"
    fwd, _ = _proc(m, [], _obs(elapsed=200), {"h0": 20.0})
    assert not fwd


def test_overlap_refused():
    m = DRSessionManager(RUN)
    ev2 = dict(EVENT, event_id="ev2")
    m.sync([EVENT, ev2], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
          _obs(), {"h0": 20.0})
    _, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r2", ev="ev2")],
                    _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_overlap"


def test_no_permission_rejected():
    m = _mgr()
    _, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                    _obs(perms=[ActionType.DECLINE_DR]), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "no_permission"


def test_unknown_event_rejected():
    m = _mgr()
    _, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="nope")],
                    _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_event_expired"


def test_no_control_specified():
    m = DRSessionManager(RUN)
    ev = {"event_id": "ev0", "start_s": 0, "end_s": 999}
    m.sync([ev], 0, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="ev0")],
                      _obs(elapsed=0), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not fwd
    assert m.parts[("p1", "ev0")].control_state == "no_control"


def test_zero_offer_no_companion():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, offered_delta_K=0.0)
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                      _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not fwd
    assert m.parts[("p1", "ev1")].control_state == "zero_offer"
    assert m.parts[("p1", "ev1")].confirmed_delta_K == 0.0


def test_absolute_target_setpoint_bounded_by_offer():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, target_setpoint_C=14.0)  # wants -6K, offer is 2K
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    comps, _ = _comp_of(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                        _obs(), {"h0": 20.0})
    assert comps[0].requested_value == 18.0  # clamped to offered magnitude


def test_companion_outcome_updates_control_state():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    m.note_outcomes([ActionOutcome(
        request_id=comp.request_id, status=OutcomeStatus.REJECTED,
        reason_code="unsupported_action", requested_action=comp)])
    assert m.parts[("p1", "ev1")].control_state == "failed:unsupported_action"


def test_snapshot_restore_roundtrip():
    m = _mgr()
    _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
          _obs(), {"h0": 20.0})
    snap = m.snapshot()
    m2 = DRSessionManager(RUN)
    m2.restore(snap)
    assert m2.project("p1").status == "accepted"
    fwd2, outs = _proc(m2, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                       _obs(), {"h0": 18.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not [d for d in fwd2
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]


# ============================================================== DR-01 ====
# Batch admission BEFORE side effects

def test_dr01_deferred_accept_no_side_effect():
    """A DEFERRED accept is never consumed by the protocol layer; it goes
    to the resolver's own bookkeeping with zero protocol state change."""
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r-defer",
             status=DecisionStatus.DEFERRED)
    batch = DecisionBatch(
        schema_version="0.1", run_id=RUN, tick_id=1, elapsed_s=100,
        snapshot_id=f"{RUN}:1", decisions=[d])
    fwd, comps, outs = m.process(batch, _obs(), {"h0": 20.0})
    assert d in fwd and not comps and not outs
    part = m.parts[("p1", "ev1")]
    assert part.status == "offered"          # NOT accepted
    assert part.confirmed_target_C is None   # no participation confirmed
    assert not m._queued                     # restore queue untouched
    assert "r-defer" not in m._by_request    # no dedup record
    # and a legal retry with the same id still works
    comp, outs2 = _accept_with_comp(m, rid="r-defer")
    assert outs2[0].reason_code == "dr_accepted" and comp


def test_dr01_stale_accept_rejected_no_side_effect():
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r-stale", effective_from_s=0)
    _, outs = _proc(m, [d], _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "stale_tick"
    assert m.parts[("p1", "ev1")].status == "offered"
    # temporal rejects are not stored: same id retried legally re-evaluates
    d2 = _dec("p1", ActionType.ACCEPT_DR, "r-stale")
    _, outs2 = _proc(m, [d2], _obs(), {"h0": 20.0})
    assert outs2[0].reason_code == "dr_accepted"


def test_dr01_crossrun_batch_no_side_effect():
    m = _mgr()
    obs = _obs()
    batch = DecisionBatch(
        schema_version="0.1", run_id="OTHER_RUN", tick_id=1, elapsed_s=100,
        snapshot_id=f"{RUN}:1", decisions=[_dec("p1", ActionType.ACCEPT_DR, "r-x")])
    fwd, comps, outs = m.process(batch, obs, {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "snapshot_mismatch"
    assert not comps
    assert m.parts[("p1", "ev1")].status == "offered"
    assert not m._by_request


def test_dr01_wrong_person_and_household_binding():
    m = _mgr()
    # unknown person
    _, outs = _proc(m, [_dec("ghost", ActionType.ACCEPT_DR, "r1")],
                    _obs(), {"h0": 20.0})
    assert outs[0].reason_code == "unknown_person"
    # right person, wrong household
    _, outs2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r2", hid="h9")],
                     _obs(), {"h0": 20.0})
    assert outs2[0].reason_code == "binding_mismatch"
    assert m.parts[("p1", "ev1")].status == "offered"


def test_dr01_invalid_batch_does_not_consume_queued_restore():
    """A malformed resident batch must not drop the coordinator's queued
    restore — companions travel with their own coordinator identity."""
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 18.0})  # restore queued
    obs = _obs(elapsed=200)
    bad = DecisionBatch(
        schema_version="0.1", run_id="WRONG", tick_id=1, elapsed_s=200,
        snapshot_id=f"{RUN}:1",
        decisions=[_dec("p1", ActionType.WITHDRAW_DR, "w")])
    fwd, comps, outs = m.process(bad, obs, {"h0": 18.0})
    rest = [c for c in comps if c.reason_code == "dr_revoke"]
    assert rest, "queued restore must survive the invalid resident batch"
    assert outs[0].reason_code == "snapshot_mismatch"
    assert m.parts[("p1", "ev1")].restore_state == "pending"


# ============================================================== DR-04 ====
# Logical-identity fingerprinting

def test_dr04_same_id_changed_action_is_conflict():
    m = _mgr()
    _, o1 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                  _obs(), {"h0": 20.0})
    assert o1[0].reason_code == "dr_accepted"
    # same id, different logical request (accept -> withdraw)
    _, o2 = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r1")],
                  _obs(), {"h0": 18.0})
    assert o2[0].status == OutcomeStatus.REJECTED
    assert o2[0].reason_code == "request_id_conflict"
    assert m.parts[("p1", "ev1")].status == "accepted"  # NOT withdrawn


def test_dr04_same_id_changed_person_or_event_conflicts():
    m = _mgr()
    _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
          _obs(), {"h0": 20.0})
    _, o = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="evX")],
                 _obs(), {"h0": 18.0})
    assert o[0].reason_code == "request_id_conflict"
    _, o2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1", value=9.9, unit="K")],
                  _obs(), {"h0": 18.0})
    assert o2[0].reason_code == "request_id_conflict"


def test_dr04_legit_retry_after_transient_reject():
    """Temporary failure never seals the id: a later legal submission of
    the same logical request is evaluated fresh."""
    m = _mgr()
    stale = _dec("p1", ActionType.ACCEPT_DR, "r1", effective_from_s=0)
    _, o1 = _proc(m, [stale], _obs(), {"h0": 20.0})
    assert o1[0].reason_code == "stale_tick"
    _, o2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                  _obs(), {"h0": 20.0})
    assert o2[0].reason_code == "dr_accepted"


# ============================================================== DR-03 ====
# Control ownership, bounded restore, transient retry

def test_dr03_clipped_still_owned_restores():
    """Applied target clipped to 5C (protocol target 4): DR still owns the
    control via the apply rid — withdraw restores the baseline."""
    m = DRSessionManager(RUN)
    ev = {"event_id": "ev1", "start_s": 100, "end_s": 200,
          "offered_delta_K": 2.0, "status": "offered"}
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 6.0})
    comps, outs = _comp_of(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                           _obs(), {"h0": 6.0})
    assert comps[0].requested_value == 4.0
    # device clipped to 5 — applied value differs from confirmed target
    _apply_ok(m, comps[0], value=5.0)
    part = m.parts[("p1", "ev1")]
    part.applied_target_C = 5.0
    fwd, outs2 = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                       _obs(), {"h0": 5.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"]
    assert rest and rest[0].requested_value == 6.0
    _apply_ok(m, rest[0])
    assert part.restore_state == "applied"


def test_dr03_resident_returns_same_value_still_superseded():
    """20 -> DR 18 -> resident 19 -> resident 18: value matches the DR
    target but ownership moved — event end must NOT restore."""
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    for rid, v in (("res-19", 19.0), ("res-18", 18.0)):
        d = _dec("p1", ActionType.REQUEST_LOCAL_SETPOINT, rid,
                 value=v, unit="degC")
        m.note_outcomes([ActionOutcome(
            request_id=rid, status=OutcomeStatus.ACCEPTED,
            reason_code="authorized", requested_action=d)])
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    fwd, _ = _proc(m, [], _obs(elapsed=200), {"h0": 18.0})
    assert not [d for d in fwd if d.reason_code == "dr_revoke"]
    assert m.parts[("p1", "ev1")].restore_state == "superseded"


def test_dr03_restore_transient_failure_retries():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    fwd, _ = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                   _obs(), {"h0": 18.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"][0]
    # the batch carrying it was bad — resolver rejected it
    m.note_outcomes([ActionOutcome(
        request_id=rest.request_id, status=OutcomeStatus.REJECTED,
        reason_code="snapshot_mismatch", requested_action=rest)])
    assert m.parts[("p1", "ev1")].restore_state == \
        "failed_transient:snapshot_mismatch"
    # next sync re-issues it with a NEW attempt id
    m.sync([EVENT], 150, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    fwd2, _ = _proc(m, [], _obs(elapsed=150), {"h0": 18.0})
    rest2 = [d for d in fwd2 if d.reason_code == "dr_revoke"]
    assert rest2 and rest2[0].request_id != rest.request_id
    _apply_ok(m, rest2[0])
    assert m.parts[("p1", "ev1")].restore_state == "applied"


def test_dr03_duplicate_restore_feedback_no_reexec():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    fwd, _ = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                   _obs(), {"h0": 18.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"][0]
    _apply_ok(m, rest)
    assert m.parts[("p1", "ev1")].restore_state == "applied"
    # the same outcome delivered again changes nothing
    _apply_ok(m, rest)
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd2, _ = _proc(m, [], _obs(elapsed=200), {"h0": 20.0})
    assert not [d for d in fwd2 if d.reason_code == "dr_revoke"]


def test_dr03_pending_restore_survives_checkpoint():
    """Restore queued but not yet executed -> resume re-issues it."""
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    m.sync([EVENT], 200, ["p1"], {"p1": "h0"}, {"h0": 18.0})  # queued
    snap = m.snapshot()
    m2 = DRSessionManager(RUN)
    m2.restore(snap)
    assert m2._queued  # pending restore re-armed as transient retry
    m2.sync([EVENT], 210, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    fwd, _ = _proc(m2, [], _obs(elapsed=210), {"h0": 18.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"]
    assert rest


def test_dr03_permanent_restore_failure_recorded_not_retried():
    m = _mgr()
    comp, _ = _accept_with_comp(m)
    _apply_ok(m, comp)
    fwd, _ = _proc(m, [_dec("p1", ActionType.WITHDRAW_DR, "r2")],
                   _obs(), {"h0": 18.0})
    rest = [d for d in fwd if d.reason_code == "dr_revoke"][0]
    m.note_outcomes([ActionOutcome(
        request_id=rest.request_id, status=OutcomeStatus.REJECTED,
        reason_code="no_permission", requested_action=rest)])
    assert m.parts[("p1", "ev1")].restore_state == \
        "failed_permanent:no_permission"
    m.sync([EVENT], 150, ["p1"], {"p1": "h0"}, {"h0": 18.0})
    fwd2, _ = _proc(m, [], _obs(elapsed=150), {"h0": 18.0})
    assert not [d for d in fwd2 if d.reason_code == "dr_revoke"]


# ============================================================== DR-05 ====
# Zero / absolute-target offer semantics

def test_dr05_zero_offer_with_absolute_target_stays_zero():
    """offered=0 + target_setpoint_C=18 + baseline 20: the explicit zero
    bound wins — confirmed target stays baseline, no 2K reduction."""
    m = DRSessionManager(RUN)
    ev = {"event_id": "ev1", "start_s": 100, "end_s": 200,
          "offered_delta_K": 0.0, "target_setpoint_C": 18.0,
          "status": "offered"}
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                      _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not [d for d in fwd
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    part = m.parts[("p1", "ev1")]
    assert part.confirmed_delta_K == 0.0
    assert part.confirmed_target_C == 20.0
    assert part.control_state == "zero_offer"


def test_dr05_no_magnitude_accept():
    m = DRSessionManager(RUN)
    ev = {"event_id": "ev0", "start_s": 0, "end_s": 999}
    m.sync([ev], 0, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1", ev="ev0")],
                      _obs(elapsed=0), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.ACCEPTED
    assert not fwd
    assert m.parts[("p1", "ev0")].control_state == "no_control"


def test_dr05_requested_exceeds_offer_clamped():
    m = _mgr()
    comps, _ = _comp_of(
        m, [_dec("p1", ActionType.ACCEPT_DR, "r1", value=5.0, unit="K")],
        _obs(), {"h0": 20.0})
    assert comps[0].requested_value == 18.0  # offered 2 bounds resident's 5


def test_dr05_cooling_direction_raises_target():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, direction="cooling")
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    comps, _ = _comp_of(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                        _obs(), {"h0": 20.0})
    assert comps[0].requested_value == 22.0


def test_dr05_invalid_direction_rejected_not_raised():
    m = DRSessionManager(RUN)
    ev = dict(EVENT, direction="bogus")
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                      _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_invalid_spec"
    assert not [d for d in fwd
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]


# ============================================================ DR-R2-02 ===

def test_r2_02_invalid_direction_leaves_participation_untouched():
    """Invalid spec rejects BEFORE any commit: status stays offered,
    no settled record, no log entry, no companion."""
    m = DRSessionManager(RUN)
    ev = dict(EVENT, direction="bogus")
    m.sync([ev], 100, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    part = m.parts[("p1", "ev1")]
    fwd, outs = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r1")],
                      _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "dr_invalid_spec"
    assert not [d for d in fwd
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    assert part.status == "offered"
    assert part.settled == {}
    assert part.control_state is None
    # a corrected direction on a DIFFERENT event still works — the bad
    # spec never poisoned the manager
    ev2 = dict(EVENT, event_id="ev2")
    m.sync([ev2], 150, ["p1"], {"p1": "h0"}, {"h0": 20.0})
    comps, outs2 = _comp_of(
        m, [_dec("p1", ActionType.ACCEPT_DR, "r2", ev="ev2")],
        _obs(elapsed=150), {"h0": 20.0})
    assert outs2[0].reason_code == "dr_accepted" and comps


def test_r2_02_future_effective_rejected_no_side_effect():
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r-future", effective_from_s=900)
    _, outs = _proc(m, [d], _obs(), {"h0": 20.0})
    assert outs[0].status == OutcomeStatus.REJECTED
    assert outs[0].reason_code == "not_yet_effective"
    assert m.parts[("p1", "ev1")].status == "offered"
    assert "r-future" not in m._by_request
    # a legal retry under the same id at a valid tick is evaluated fresh
    _, outs2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "r-future")],
                     _obs(), {"h0": 20.0})
    assert outs2[0].reason_code == "dr_accepted"


def test_r2_02_valid_until_expired_rejected():
    m = _mgr()
    d = _dec("p1", ActionType.ACCEPT_DR, "r-old", valid_until_s=50)
    _, outs = _proc(m, [d], _obs(), {"h0": 20.0})
    assert outs[0].reason_code == "expired_request"
    assert m.parts[("p1", "ev1")].status == "offered"


# ============================================================ DR-R2-03 ===
# A confirmed request record can never be overwritten by a mismatched
# re-submission — regardless of WHICH field changed.

def _replay_after_corruption(corrupt_kw):
    m = _mgr()
    _, o1 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                  _obs(), {"h0": 20.0})
    assert o1[0].reason_code == "dr_accepted"
    _, o2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "shared",
                           **corrupt_kw)], _obs(), {"h0": 18.0})
    assert o2[0].status == OutcomeStatus.REJECTED
    # the original record survived: replay still returns the acceptance
    _, o3 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                  _obs(), {"h0": 18.0})
    assert o3[0].reason_code == "dr_accepted"
    return m


def test_r2_03_wrong_household_cannot_overwrite_record():
    m = _replay_after_corruption({"hid": "h9"})
    assert m._by_request["shared"]["fp"][0] == "p1"
    assert m._by_request["shared"]["fp"][1] == "h0"  # original intact


def test_r2_03_different_person_cannot_overwrite_record():
    # a second known person re-using the same rid
    m2 = _mgr(pids=("p1", "p2"))
    _, o1 = _proc(m2, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                  _obs(pids=("p1", "p2")), {"h0": 20.0})
    assert o1[0].reason_code == "dr_accepted"
    _, o2 = _proc(m2, [_dec("p2", ActionType.ACCEPT_DR, "shared",
                            hid="h1")],
                  _obs(pids=("p1", "p2")), {"h0": 18.0})
    assert o2[0].status == OutcomeStatus.REJECTED
    _, o3 = _proc(m2, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                  _obs(), {"h0": 18.0})
    assert o3[0].reason_code == "dr_accepted"


def test_r2_03_event_action_value_unit_variants_preserved():
    for kw in ({"ev": "evX"},
               {"value": 9.9, "unit": "K"},
               {"unit": "degC", "value": 15.0}):
        _replay_after_corruption(kw)


def test_r2_03_unknown_person_submission_does_not_seal_rid():
    """An unknown-person submission never mints a record — a later legal
    request under the same id is evaluated fresh, not conflicted."""
    m = _mgr()
    _, outs = _proc(m, [_dec("ghost", ActionType.ACCEPT_DR, "shared")],
                    _obs(), {"h0": 20.0})
    assert outs[0].reason_code == "unknown_person"
    _, outs2 = _proc(m, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                     _obs(), {"h0": 20.0})
    assert outs2[0].reason_code == "dr_accepted"


def test_r2_03_record_protection_survives_checkpoint():
    m = _replay_after_corruption({"hid": "h9"})
    snap = m.snapshot()
    m2 = DRSessionManager(RUN)
    m2.restore(snap)
    # after resume: corrupt resubmission still conflict, replay still ok
    _, oc = _proc(m2, [_dec("p1", ActionType.ACCEPT_DR, "shared",
                            hid="h9")], _obs(), {"h0": 18.0})
    assert oc[0].reason_code == "request_id_conflict"
    _, ok = _proc(m2, [_dec("p1", ActionType.ACCEPT_DR, "shared")],
                  _obs(), {"h0": 18.0})
    assert ok[0].reason_code == "dr_accepted"
