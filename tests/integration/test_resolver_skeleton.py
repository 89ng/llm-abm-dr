"""Resolver skeleton: determinism, dedup, permissions, arrival-order freedom."""
from __future__ import annotations

import itertools

from urban_energy.contracts import (
    ActionType,
    CONTRACT_VERSION,
    ComfortReference,
    ComfortState,
    Decision,
    DecisionBatch,
    DecisionStatus,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
)
from urban_energy.simulation.action_resolver import ActionResolverSkeleton


def _obs() -> ObservationBatch:
    perms = [ActionType.HOLD, ActionType.REQUEST_LOCAL_SETPOINT,
             ActionType.ACCEPT_DR, ActionType.DECLINE_DR, ActionType.WITHDRAW_DR]
    return ObservationBatch(
        schema_version=CONTRACT_VERSION, run_id="t", tick_id=0, elapsed_s=0,
        snapshot_id="t:0", observation_delta_s=0,
        persons=[
            PersonObservation(
                person_id=pid, household_id="h1", presence=True,
                indoor_temperature_C=19.0,
                comfort_reference=ComfortReference(low_C=19.0, high_C=22.0),
                comfort_state=ComfortState(),
                control_capabilities=perms, control_permissions=perms,
            )
            for pid in ("p1", "p2")
        ],
    )


def _dec(pid: str, rid: str, value: float) -> Decision:
    return Decision(
        request_id=rid, person_id=pid, household_id="h1",
        action_type=ActionType.REQUEST_LOCAL_SETPOINT,
        requested_value=value, unit="degC", effective_from_s=0,
        policy_kind=PolicyKind.SCRIPTED_FEEDBACK,
        decision_status=DecisionStatus.READY)


def _batch(decisions: list[Decision]) -> DecisionBatch:
    return DecisionBatch(
        schema_version=CONTRACT_VERSION, run_id="t", tick_id=0, elapsed_s=0,
        snapshot_id="t:0", decisions=decisions)


def test_arrival_order_does_not_change_winner() -> None:
    obs = _obs()
    base = [_dec("p1", "r1", 21.0), _dec("p2", "r2", 22.0)]
    results = set()
    for perm in itertools.permutations(base):
        resolver = ActionResolverSkeleton()
        controls, outcomes = resolver.resolve(_batch(list(perm)), obs, None, None)
        winner = controls.household_controls[0].room_target_C
        results.add(winner)
    assert len(results) == 1  # deterministic winner regardless of arrival


def test_duplicate_request_id_is_idempotent() -> None:
    resolver = ActionResolverSkeleton()
    obs = _obs()
    resolver.resolve(_batch([_dec("p1", "r1", 21.0)]), obs, None, None)
    _, outcomes = resolver.resolve(_batch([_dec("p1", "r1", 21.0)]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.DUPLICATE


def test_stale_decision_rejected() -> None:
    resolver = ActionResolverSkeleton()
    obs = _obs().model_copy(update={"elapsed_s": 300})
    batch = _batch([_dec("p1", "r9", 21.0)]).model_copy(
        update={"elapsed_s": 300})
    _, outcomes = resolver.resolve(batch, obs, None, None)
    assert outcomes[0].status == OutcomeStatus.REJECTED
    assert outcomes[0].reason_code == "stale_tick"


def test_future_effective_decision_rejected_not_redated() -> None:
    resolver = ActionResolverSkeleton()
    obs = _obs()
    d = _dec("p1", "r9", 21.0).model_copy(update={"effective_from_s": 900})
    _, outcomes = resolver.resolve(_batch([d]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.REJECTED
    assert outcomes[0].reason_code == "not_yet_effective"
    # not consumed: the same rid resolves when actually due
    obs2 = obs.model_copy(update={"elapsed_s": 900})
    batch2 = _batch([d]).model_copy(update={"elapsed_s": 900})
    _, outcomes2 = resolver.resolve(batch2, obs2, None, None)
    assert outcomes2[0].status in (OutcomeStatus.ACCEPTED,
                                   OutcomeStatus.CLIPPED)


def test_no_permission_rejected_and_fed_back() -> None:
    obs = _obs()
    obs.persons[0].control_permissions = [ActionType.HOLD]
    resolver = ActionResolverSkeleton()
    _, outcomes = resolver.resolve(_batch([_dec("p1", "r1", 21.0)]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.REJECTED
    assert outcomes[0].reason_code == "no_permission"
    assert outcomes[0].requested_action.person_id == "p1"  # echoed back to policy


def test_setpoint_clipped_to_bounds() -> None:
    resolver = ActionResolverSkeleton()
    _, outcomes = resolver.resolve(_batch([_dec("p1", "r1", 60.0)]), _obs(), None, None)
    assert outcomes[0].status == OutcomeStatus.CLIPPED
    assert outcomes[0].validated_action.value == 30.0
    assert outcomes[0].validated_action.clipped_from == 60.0


def test_non_ready_decision_never_applied() -> None:
    """DEFERRED/etc decisions are skipped and do NOT consume the request id,
    so a later READY retry with the same id can still be applied."""
    resolver = ActionResolverSkeleton()
    obs = _obs()
    deferred = _dec("p1", "r1", 21.0).model_copy(
        update={"decision_status": DecisionStatus.DEFERRED})
    controls, outcomes = resolver.resolve(_batch([deferred]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.REJECTED
    assert outcomes[0].reason_code == "decision_not_ready"
    assert controls.household_controls == []

    # same request_id retried as READY is applied (id was not consumed)
    controls, outcomes = resolver.resolve(
        _batch([_dec("p1", "r1", 21.0)]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.ACCEPTED
    assert controls.household_controls[0].room_target_C == 21.0


def test_batch_metadata_mismatch_rejects_all() -> None:
    """Decisions stamped for a different snapshot/tick/run are never applied
    and do not consume request ids."""
    resolver = ActionResolverSkeleton()
    obs = _obs()
    stale_batch = _batch([_dec("p1", "r1", 21.0)]).model_copy(
        update={"snapshot_id": "t:old"})
    controls, outcomes = resolver.resolve(stale_batch, obs, None, None)
    assert outcomes[0].status == OutcomeStatus.REJECTED
    assert outcomes[0].reason_code == "snapshot_mismatch"
    assert controls.household_controls == []

    wrong_run = _batch([_dec("p1", "r2", 22.0)]).model_copy(
        update={"run_id": "other-run"})
    _, outcomes = resolver.resolve(wrong_run, obs, None, None)
    assert outcomes[0].reason_code == "snapshot_mismatch"

    wrong_tick = _batch([_dec("p1", "r3", 23.0)]).model_copy(
        update={"tick_id": 7})
    _, outcomes = resolver.resolve(wrong_tick, obs, None, None)
    assert outcomes[0].reason_code == "snapshot_mismatch"

    # none of the rejected ids were consumed
    controls, outcomes = resolver.resolve(
        _batch([_dec("p1", "r1", 21.0)]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.ACCEPTED


def test_dedup_state_survives_snapshot_restore() -> None:
    """The request-id dedup table is checkpoint state: after restore, a
    replayed request is still a duplicate (review A D3)."""
    resolver = ActionResolverSkeleton()
    obs = _obs()
    resolver.resolve(_batch([_dec("p1", "r1", 21.0)]), obs, None, None)

    restored = ActionResolverSkeleton()
    restored.restore(resolver.snapshot())
    _, outcomes = restored.resolve(
        _batch([_dec("p1", "r1", 25.0)]), obs, None, None)
    assert outcomes[0].status == OutcomeStatus.DUPLICATE
