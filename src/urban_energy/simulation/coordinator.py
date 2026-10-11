"""Coordinator skeleton: the single causal clock and per-interval sequence.

Implements the ordering required by docs/handoff/03_SHARED_CONTRACT.md
"每个协调区间的顺序". M5 fills in: event-driven interval splitting, real
component wiring, transport, checkpoint completeness and resume. This skeleton
runs any components satisfying the contracts protocols, so M1–M4 can already
integration-test against it.

Simulation time is authoritative: components read a frozen snapshot at the
start of [t, t+dt), decisions are merged, physics advances, comfort is
integrated only on completed physics, then feedback and checkpoint commit.
"""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    DecisionBatch,
    FeedbackBatch,
    ObservationBatch,
    StepResult,
    ValidatedControls,
)
from .action_resolver import ActionResolverSkeleton


@dataclass
class TickRecord:
    tick_id: int
    elapsed_s: int
    dt_s: int
    snapshot_id: str
    step_result_path: str | None = None


@dataclass
class RunState:
    """Coordinator-owned state: causal clock and interval bookkeeping.

    Physics state lives in the backend, policy state in the policy, replay
    cursor in the source — this class only owns the clock and tick records."""
    run_id: str
    tick_id: int = 0
    elapsed_s: int = 0
    records: list[TickRecord] = field(default_factory=list)


class Coordinator:
    """Skeleton coordinator over protocol-injected components."""

    def __init__(
        self,
        behavior_source: Any,      # contracts.BehaviorSource
        resident_policy: Any,      # contracts.ResidentPolicy
        thermal_backend: Any,      # contracts.ThermalBackend
        comfort_evaluator: Any,    # contracts.ComfortEvaluator
        action_resolver: Any | None = None,
    ) -> None:
        self.behavior_source = behavior_source
        self.resident_policy = resident_policy
        self.thermal_backend = thermal_backend
        self.comfort_evaluator = comfort_evaluator
        self.action_resolver = action_resolver or ActionResolverSkeleton()

    async def tick(
        self,
        state: RunState,
        dt_s: int,
        observation: ObservationBatch,
        physics_state: Any,
        weather: Any,
        capabilities: dict | None = None,
    ) -> tuple[StepResult, FeedbackBatch]:
        """One coordination interval [elapsed_s, elapsed_s + dt_s)."""
        run_id, tick_id, t = state.run_id, state.tick_id, state.elapsed_s

        # 1) frozen inputs: observation already materialized by the caller.
        # 2) cheap advance for all residents, then select due persons.
        schedule = self.resident_policy.advance(observation)

        # 3) decisions for due residents only; others keep current controls.
        if schedule.due_person_ids:
            due_obs = observation.model_copy(deep=True)
            due_obs.persons = [
                p for p in observation.persons if p.person_id in schedule.due_person_ids
            ]
            decision_batch: DecisionBatch = await self.resident_policy.decide(due_obs)
        else:
            decision_batch = DecisionBatch(
                schema_version=CONTRACT_VERSION, run_id=run_id, tick_id=tick_id,
                elapsed_s=t, snapshot_id=observation.snapshot_id, decisions=[])

        # 4) validate + merge -> effective controls (never arrival-order dependent)
        controls: ValidatedControls
        controls, outcomes = self.action_resolver.resolve(
            decision_batch, observation, capabilities, None)

        # 5) physics over the interval (backend may substep internally)
        frame: BehaviorFrame = await self.behavior_source.frame(t, dt_s)
        step: StepResult = self.thermal_backend.step(
            physics_state, dt_s, weather, frame, controls)

        # 6) comfort integrated only on the completed physics segments
        comfort_state = self.comfort_evaluator.advance(
            None, step, None)

        # 7) feedback for the next checkpoint
        feedback = FeedbackBatch(
            schema_version=CONTRACT_VERSION, run_id=run_id,
            tick_id=tick_id + 1, elapsed_s=t + dt_s,
            snapshot_id=f"{run_id}:{tick_id + 1}",
            action_outcomes=outcomes,
            persons=[], events=[],
        )
        self.resident_policy.ingest_feedback(feedback)

        state.records.append(TickRecord(
            tick_id=tick_id, elapsed_s=t, dt_s=dt_s,
            snapshot_id=observation.snapshot_id))
        state.tick_id += 1
        state.elapsed_s += dt_s
        return step, feedback


def write_checkpoint_atomic(run_dir: Path, state: RunState,
                            component_states: dict[str, dict]) -> Path:
    """Write checkpoint via temp file + atomic rename; complete marker last.

    Binds: run_id, completed intervals (tick records), per-component snapshots.
    Partial recovery (some persons new-time / env old-time) is not possible
    because the file commits atomically."""
    ckpt = {
        "schema_version": CONTRACT_VERSION,
        "run_id": state.run_id,
        "tick_id": state.tick_id,
        "elapsed_s": state.elapsed_s,
        "records": [r.__dict__ for r in state.records],
        "components": component_states,
    }
    tmp = run_dir / "checkpoint.json.tmp"
    final = run_dir / "checkpoint.json"
    tmp.write_text(json.dumps(ckpt, indent=2), encoding="utf-8")
    os.replace(tmp, final)
    return final


def load_checkpoint(run_dir: Path) -> dict:
    return json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
