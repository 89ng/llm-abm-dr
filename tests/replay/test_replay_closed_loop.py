"""scripted_feedback closed loop through the full contract path."""
from __future__ import annotations

import pytest

from replay_helpers import run

from urban_energy.behavior.adapters import (
    Hvac15MinConfig,
    Hvac15MinSource,
)
from urban_energy.contracts import (
    CONTRACT_VERSION,
    ActionType,
    DecisionBatch,
    DecisionStatus,
    OutcomeStatus,
    PolicyKind,
    Decision,
)
from urban_energy.replay import (
    FixtureResolver,
    ScriptedFeedbackPolicy,
    composed_run,
    run_fixture_loop,
)


class _ConstBehavior:
    """Trivial occupied-home behavior for loop tests."""

    source_kind = None

    def __init__(self, run_id="t", households=("h1",), power_W=150.0):
        self.run_id = run_id
        self.households = list(households)
        self.power_W = power_W
        self._cursor = 0

    def reset(self, *a, **k):
        pass

    async def frame(self, elapsed_s, dt_s):
        from urban_energy.contracts import (
            BehaviorFrame, HouseholdBehavior, OccupancySemantics, SourceKind)
        self._cursor = elapsed_s + dt_s
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self.run_id,
            tick_id=elapsed_s // dt_s, elapsed_s=elapsed_s, dt_s=dt_s,
            source_kind=SourceKind.SCRIPTED, source_run_id="const",
            households=[HouseholdBehavior(
                household_id=h, occupants_present=1, occupants_sleeping=0,
                occupancy_semantics=OccupancySemantics.COUNT,
                non_hvac_electric_power_W=self.power_W,
                authoritative_power="aggregate",
                activity_code="at_home_other",
                mapping_provenance="const test source")
                for h in self.households])

    def snapshot(self):
        return {"cursor": self._cursor}

    def restore(self, state):
        self._cursor = state["cursor"]


def test_cold_room_triggers_setpoint_request_and_physics(scenario) -> None:
    """Request precedes response; temperature moves via physics, not the
    policy writing state directly."""
    scenario.horizon_s = 3600
    res = run(run_fixture_loop(scenario, _ConstBehavior(),
                               ScriptedFeedbackPolicy()))
    reqs = [d for b in res.decisions for d in b.decisions
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
    assert reqs, "cold room never produced a setpoint request"
    first_tick = reqs[0].effective_from_s
    # temperature starts at 17 C (below comfort_low 19); target rises
    temps = [s.next_state.households["h1"].T_air_C
             for s in res.step_results]
    assert temps[-1] > temps[0]
    # request happened before the temperature actually rose: physics lag
    idx = first_tick // 300
    assert temps[idx] < 19.0


def test_rejection_feeds_back_to_policy(scenario) -> None:
    scenario.permissions = {}  # nobody may request anything
    scenario.horizon_s = 3600
    res = run(run_fixture_loop(scenario, _ConstBehavior(),
                               ScriptedFeedbackPolicy()))
    rej = [o for s in res.step_results for o in s.action_outcomes
           if o.status == OutcomeStatus.REJECTED]
    assert rej
    # the applied target never moved to the requested value
    assert all(s.next_state.households["h1"].room_target_C == 20.0
               for s in res.step_results)


def test_duplicate_request_id_deduped(scenario) -> None:
    resolver = FixtureResolver({"p1": ["request_local_setpoint"]})
    d = Decision(request_id="r1", person_id="p1", household_id="h1",
                 action_type=ActionType.REQUEST_LOCAL_SETPOINT,
                 requested_value=21.0, unit="degC",
                 policy_kind=PolicyKind.SCRIPTED_FEEDBACK,
                 decision_status=DecisionStatus.READY)
    b = DecisionBatch(schema_version=CONTRACT_VERSION, run_id="t",
                      tick_id=0, elapsed_s=0, snapshot_id="s0",
                      decisions=[d])
    c1, o1 = resolver.resolve(b)
    assert o1[0].status == OutcomeStatus.ACCEPTED
    # a transport-level retry of the same logical decision is a duplicate
    b2 = b.model_copy(update={"tick_id": 1, "elapsed_s": 300})
    c2, o2 = resolver.resolve(b2)
    assert o2[0].status == OutcomeStatus.DUPLICATE


def test_resolver_order_independent(scenario) -> None:
    """Two conflicting requests from the same household resolve the same way
    regardless of arrival order (stable rule)."""
    perms = {"p1": ["request_local_setpoint"]}
    resolver1, resolver2 = FixtureResolver(perms), FixtureResolver(perms)
    mk = lambda rid, v: Decision(
        request_id=rid, person_id="p1", household_id="h1",
        action_type=ActionType.REQUEST_LOCAL_SETPOINT,
        requested_value=v, unit="degC",
        policy_kind=PolicyKind.SCRIPTED_FEEDBACK,
        decision_status=DecisionStatus.READY)
    b1 = DecisionBatch(schema_version=CONTRACT_VERSION, run_id="t",
                       tick_id=0, elapsed_s=0, snapshot_id="s",
                       decisions=[mk("a", 19.0), mk("z", 24.0)])
    b2 = b1.model_copy(update={"decisions": [mk("z", 24.0), mk("a", 19.0)]})
    c1, _ = resolver1.resolve(b1)
    c2, _ = resolver2.resolve(b2)
    assert (c1.household_controls[0].room_target_C
            == c2.household_controls[0].room_target_C == 24.0)


def test_policy_snapshot_restore(scenario) -> None:
    p1, p2 = ScriptedFeedbackPolicy(), ScriptedFeedbackPolicy()
    src = _ConstBehavior()
    r1 = run(run_fixture_loop(scenario, src, p1))
    # snapshot after a real run, restore into a fresh policy, continue
    snap = p1.snapshot()
    p2.restore(snap)
    assert p1.snapshot() == p2.snapshot()


def test_composed_run_requires_policy(synth, scenario) -> None:
    src = Hvac15MinSource(Hvac15MinConfig(
        path=synth / "households" / "synth_hvac15min.csv",
        household_ids=["0"]))
    src.reset({"run_id": "c"})
    with pytest.raises(ValueError, match="ResidentPolicy"):
        run(composed_run(scenario, src, None))
    ok = run(composed_run(scenario, src, ScriptedFeedbackPolicy()))
    assert ok.step_results
