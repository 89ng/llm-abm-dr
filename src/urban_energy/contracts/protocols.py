"""Component protocol interfaces (contract v0.1).

Internal calls use Python types directly; cross-process transport uses the
JSONL serde in .serde. See docs/handoff/03_SHARED_CONTRACT.md "Python 目标接口".
"""
from __future__ import annotations

from typing import Any, Protocol

from .behavior_frame import BehaviorFrame
from .decisions import (
    ActionOutcome,
    DecisionBatch,
    DecisionSchedule,
    ValidatedControls,
)
from .feedback import FeedbackBatch
from .observation import ObservationBatch
from .step_result import StepResult


class BehaviorSource(Protocol):
    """Occupancy / activity / non-HVAC input. May be a fixed replay cursor or
    a realtime generator."""

    def reset(self, run_config: Any, entity_map: Any) -> None: ...

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame: ...

    def snapshot(self) -> dict: ...

    def restore(self, state: dict) -> None: ...


class ResidentPolicy(Protocol):
    """Comfort-driven control feedback. advance() is the cheap per-checkpoint
    update (no LLM); decide() is reserved for due residents."""

    def reset(self, profiles: Any, seed_spec: Any) -> None: ...

    def advance(self, observations: ObservationBatch) -> DecisionSchedule: ...

    async def decide(self, observations: ObservationBatch) -> DecisionBatch: ...

    def ingest_feedback(self, feedback: FeedbackBatch) -> None: ...

    def snapshot(self) -> dict: ...

    def restore(self, state: dict) -> None: ...


class ThermalBackend(Protocol):
    """Shared physics backend. Deterministic on the CPU reference; agnostic to
    which behavior family produced the controls."""

    def reset(self, parameters: Any, initial_state: Any) -> None: ...

    def step(
        self,
        state: Any,
        dt_s: int,
        weather: Any,
        behavior: BehaviorFrame,
        validated_controls: ValidatedControls,
    ) -> StepResult: ...


class ComfortEvaluator(Protocol):
    """Sole owner of discomfort exposure integration and continuous
    out-of-band duration."""

    def reset(self, profiles: Any, initial_state: Any) -> None: ...

    def advance(
        self,
        comfort_state: Any,
        completed_physics_segments: Any,
        profiles: Any,
    ) -> Any: ...

    def snapshot(self) -> dict: ...

    def restore(self, state: dict) -> None: ...


class ActionResolver(Protocol):
    """Validates decisions against capabilities/permissions, merges
    same-household and shared-building actions by stable rules, and produces
    effective controls plus per-request outcomes."""

    def resolve(
        self,
        decisions: DecisionBatch,
        snapshot: ObservationBatch,
        capabilities: Any,
        active_controls: Any,
    ) -> tuple[ValidatedControls, list[ActionOutcome]]: ...
