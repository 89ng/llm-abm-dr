"""Replay resident intent, including empty ticks, through the unmodified control loop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..behavior.adapters.trace import sha256_file
from ..contracts import DecisionBatch, DecisionSchedule, ObservationBatch
from ..study.warmup import digest


def canonical_outputs(result, segments, comfort) -> dict:
    # Run identifiers and protocol receipts belong to the intervention log.
    # Compare every physical output, substep and accumulated comfort channel.
    return {
        "tick_id": result.tick_id,
        "elapsed_s": result.elapsed_s,
        "physical_sha256": digest(result.model_dump(mode="json", exclude={"run_id", "action_outcomes"})),
        "comfort_sha256": digest(
            [comfort.snapshot()["internal"], [s.model_dump(mode="json") for s in segments]]
        ),
    }


class DecisionReplayPolicy:
    def __init__(self, path: Path, *, frozen_counterfactual: bool = False):
        self.path = Path(path)
        self.outputs = self.path.with_name("canonical_outputs.jsonl")
        self.frozen = frozen_counterfactual
        self.identity = (sha256_file(self.path), None if self.frozen else sha256_file(self.outputs))
        self.reset(None, None)

    def reset(self, profiles: Any, seed_spec: Any) -> None:
        self.cursor = self.output_cursor = 0
        self.batch: DecisionBatch | None = None

    def advance(self, obs: ObservationBatch) -> DecisionSchedule:
        with self.path.open("rb") as stream:
            stream.seek(self.cursor)
            line = stream.readline()
            self.cursor = stream.tell()
        if not line:
            raise ValueError("Decision replay exhausted before the simulation")
        batch = DecisionBatch.model_validate_json(line)
        if (batch.tick_id, batch.elapsed_s, batch.snapshot_id) != (
            obs.tick_id,
            obs.elapsed_s,
            f"{batch.run_id}:{obs.tick_id}",
        ):
            raise ValueError("Decision replay clock or snapshot mismatch")
        self.batch = batch.model_copy(update={"run_id": obs.run_id, "snapshot_id": obs.snapshot_id})
        # The runner must call decide even for an empty recorded batch.
        return DecisionSchedule(due_person_ids=[p.person_id for p in obs.persons])

    async def decide(self, due_obs: ObservationBatch) -> DecisionBatch:
        if self.batch is None:
            raise ValueError("Replay decision without a matching tick")
        batch, self.batch = self.batch, None
        return batch

    def verify(self, actual: dict) -> None:
        if self.frozen:
            return
        with self.outputs.open("rb") as stream:
            stream.seek(self.output_cursor)
            expected = json.loads(stream.readline())
            self.output_cursor = stream.tell()
        if actual != expected:
            raise ValueError(f"Physical or comfort replay diverged at tick {actual['tick_id']}")

    def finish(self) -> None:
        if self.cursor != self.path.stat().st_size or (
            not self.frozen and self.output_cursor != self.outputs.stat().st_size
        ):
            raise ValueError("Trailing records after decision replay")

    def ingest_feedback(self, feedback: Any) -> None:
        pass

    def snapshot(self) -> dict:
        return {
            "cursor": self.cursor,
            "output_cursor": self.output_cursor,
            "identity": list(self.identity),
        }

    def restore(self, state: dict) -> None:
        if tuple(state["identity"]) != self.identity:
            raise ValueError("Replay sources changed after checkpoint")
        self.cursor, self.output_cursor = state["cursor"], state["output_cursor"]
