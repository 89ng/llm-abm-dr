"""Interrupt-driven resident policy. No agent runtime, hidden dialogue or vector memory."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime
from enum import Enum
from typing import Any, cast

from openai import OpenAIError
from openai.types.chat import completion_create_params
from pydantic import ValidationError

from ...contracts import ActionType as A
from ...contracts import (
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
)
from ...contracts.feasibility import feasible_actions
from ..episodes import EpisodeMemoryStore, usual_at
from ..interventions import SYSTEM
from .client import LLMClient, scientific_temperature
from .client import _estimate_context_tokens as _estimate_input_tokens
from .decision_schema import decision_response_format, parse_choice
from .live_budget import LiveBudgetExhausted


class RuntimeMode(str, Enum):
    P0_DECISION_ONLY = "P0_DECISION_ONLY"
    P1_MODE_M = "P1_MODE_M"
    P1_MODE_F = "P1_MODE_F"


def compact(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


_FIELDS = {
    A.HOLD: "reason",
    A.REQUEST_LOCAL_SETPOINT: "requested_value (absolute 5 to 30), unit=degC, reason",
    A.ACCEPT_DR: "dr_event_id, requested_value (positive, at most offered_delta_K), unit=K, reason",
    A.DECLINE_DR: "dr_event_id, reason",
    A.WITHDRAW_DR: "dr_event_id, reason",
}
_SUPPORTED = frozenset(_FIELDS)
_OPTIONS = {"chat_template_kwargs": {"enable_thinking": False}}


class DecisionOnlyResidentPolicy:
    policy_kind = PolicyKind.LLM

    def __init__(
        self,
        client: LLMClient,
        *,
        mode: str = "P0_DECISION_ONLY",
        memory_enabled: bool = True,
        temperature: float | None = None,
        biographies: dict[str, str] | None = None,
        dwellings: dict[str, str] | None = None,
        usual: dict | None = None,
    ):
        self.client = client
        self.mode = RuntimeMode(mode)
        self.memory_enabled = memory_enabled
        if temperature is None:
            temperature = getattr(getattr(client, "config", None), "scientific_temperature", 0.0)
        self.temperature = scientific_temperature(temperature)
        self.biographies = biographies or {}
        self.dwellings = dwellings or {}
        self.usual = usual or {}
        self.memory: EpisodeMemoryStore | None = None
        self.mock_endpoint: Any = None
        self.mock_http_client: Any = None
        self.reset([], {})

    def reset(self, profiles: Any, seed_spec: Any) -> None:
        self.seed = int(
            seed_spec.get("base_seed", 0)
            if isinstance(seed_spec, dict)
            else getattr(seed_spec, "base_seed", 0)
        )
        self.seen: set[tuple[str, str]] = set()
        self.last: dict[str, int] = {}
        self.counts: Counter[str] = Counter(dict.fromkeys(["strict", "repaired", "retried", "failed"], 0))
        self.coordinator_failures: list[dict] = []
        self.prefixes: dict[str, str] = {}
        self.usual_local_controls: dict[str, bool] = {}

    def _triggers(self, obs: ObservationBatch, p: PersonObservation) -> dict[str, set[str]]:
        """Return unconsumed reasons and their receipt IDs without acknowledging delivery."""
        pid, event = p.person_id, p.dr_event
        triggers: dict[str, set[str]] = {}

        def add(reason: str, key: str) -> None:
            if (pid, key) not in self.seen:
                triggers.setdefault(reason, set()).add(key)

        if event and (event.status or "offered") == "offered":
            add("offer", "offer:" + event.event_id)
        if (
            p.presence
            and p.comfort_state.continuous_discomfort_s >= 1800
            and obs.elapsed_s - self.last.get(pid, -3600) >= 3600
        ):
            triggers["discomfort"] = set()
        for outcome in p.previous_action_outcomes or (
            [p.previous_action_outcome] if p.previous_action_outcome else []
        ):
            if outcome.status in (OutcomeStatus.REJECTED, OutcomeStatus.CLIPPED):
                add("control", "outcome:" + outcome.request_id)
        if self.mode != RuntimeMode.P0_DECISION_ONLY:
            for e in obs.events:
                if e.event_type == "wet_job_conflict" and e.person_id in (None, pid):
                    add("wet_job_conflict", "wet:" + e.event_id)
        return triggers

    def advance(self, obs: ObservationBatch) -> DecisionSchedule:
        reasons = {p.person_id: list(due) for p in obs.persons if (due := self._triggers(obs, p))}
        return DecisionSchedule(due_person_ids=sorted(reasons), reason_codes=reasons)

    def messages(
        self,
        batch: ObservationBatch,
        p: PersonObservation,
        allowed: frozenset[A],
        errors: list[dict] | None = None,
    ) -> list[dict]:
        pid = p.person_id
        prefix = self.prefixes.get(pid)
        if prefix is None:
            bio = self.biographies.get(
                pid, self.biographies.get(p.household_id, "Resident of this dwelling.")
            )
            # A temporary compressor lock changes the action set, not the dwelling.
            local = self.usual_local_controls.get(
                pid, A.REQUEST_LOCAL_SETPOINT in p.control_permissions and p.local_heating_authority
            )
            default = (
                "You can adjust the room heating target."
                if local
                else "Heating is managed by the building."
            )
            dwelling = self.dwellings.get(p.household_id, default)
            prefix = f"Resident\n{bio}\n\nDwelling and available controls\n{dwelling}"
            if local or pid in self.usual_local_controls or p.household_id in self.dwellings:
                self.prefixes[pid] = prefix
        now = datetime.fromisoformat(batch.calendar_time) if batch.calendar_time else None
        hour = now.hour if now else batch.elapsed_s // 3600 % 24
        usual = usual_at(self.usual, p, hour)
        comparison = (
            f"The usual temperature at this hour is {usual:.1f}°C."
            if usual is not None
            else "No usual temperature is recorded for this hour."
        )
        temp = p.indoor_temperature_C
        situation = f"The room is {temp:.1f}°C." if temp is not None else f"The room feels {p.sensation}."
        situation += " " + comparison
        event = p.dr_event
        state: dict[str, Any] = {
            "time": batch.calendar_time,
            "present": p.presence,
            "activity": p.current_activity,
            "room_C": temp,
            "target_C": p.requested_setpoint_C,
            "usual_C": usual,
            "comfort_band_C": [p.comfort_reference.low_C, p.comfort_reference.high_C],
            "continuous_discomfort_s": p.comfort_state.continuous_discomfort_s,
            "outcomes": [
                {
                    "action": o.requested_action.action_type.value,
                    "status": o.status.value,
                    "reason": o.reason_code,
                }
                for o in (
                    p.previous_action_outcomes
                    or ([p.previous_action_outcome] if p.previous_action_outcome else [])
                )
            ],
        }
        if event is not None:
            state["event"] = event.model_dump(mode="json", exclude_none=True)
        signals = [
            e.payload
            for e in batch.events
            if e.person_id in (None, pid)
            and (
                e.event_type == "intervention"
                or (self.mode != RuntimeMode.P0_DECISION_ONLY and e.event_type == "wet_job_conflict")
            )
        ]
        if signals:
            state["notifications"] = signals
        if errors:
            state["validation_errors"] = errors
        previous = []
        if self.memory_enabled and now and self.memory:
            episode = self.memory.previous(pid, now.date())
            if episode:
                previous.append(episode.summary())
        actions = {a.value: _FIELDS[a] for a in sorted(allowed, key=lambda a: a.value)}
        while True:
            sections = [
                prefix,
                "Current situation\n" + situation,
                "Current state\n" + compact(state),
            ]
            if previous:
                sections.append("Previous evening\n" + "\n".join(previous))
            sections.append("Permitted actions\n" + compact(actions))
            messages = [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": "\n\n".join(sections)},
            ]
            if _estimate_input_tokens(messages) <= 3840:
                return messages
            if not previous:
                raise ValueError("Resident prompt exceeds 3840 input tokens")
            previous.pop(0)

    async def _choose(self, obs: ObservationBatch, p: PersonObservation) -> tuple[Decision, str, int]:
        rid = f"{obs.run_id}:resident:{obs.tick_id}:{p.household_id}:{p.person_id}"
        allowed = feasible_actions(p) & _SUPPORTED
        attempts = 0
        status = "deterministic"
        payload: dict = {"action_type": "hold", "reason": "No other permitted action."}
        if allowed != {A.HOLD}:
            response_format = cast(
                completion_create_params.ResponseFormat, decision_response_format(p, allowed)
            )
            errors: list[dict] | None = None
            status = "failed"
            remaining = min(3, self.client.config.retry.max_attempts)
            for correction in range(2):
                if remaining <= 0:
                    break
                try:
                    result = await self.client.complete(
                        self.messages(obs, p, allowed, errors),
                        temperature=self.temperature,
                        max_tokens=256,
                        seed=self.seed,
                        response_format=response_format,
                        provider_options=_OPTIONS,
                        max_attempts=remaining,
                        request_id=rid,
                        tags={
                            "run_id": obs.run_id,
                            "person_id": p.person_id,
                            "household_id": p.household_id,
                            "tick_id": str(obs.tick_id),
                            "correction": str(correction),
                        },
                    )
                except (OpenAIError, TimeoutError, LiveBudgetExhausted, ValueError):
                    break
                used = max(1, result.stats.attempts)
                remaining -= used
                attempts += used
                try:
                    choice, repaired = parse_choice(
                        result.content or "", result.stats.finish_reason, p, allowed
                    )
                except ValidationError as exc:
                    errors = [
                        dict(e)
                        for e in exc.errors(
                            include_url=False, include_input=False, include_context=False
                        )[:6]
                    ]
                except ValueError as exc:
                    errors = [{"type": "invalid_choice", "msg": str(exc)[:160]}]
                else:
                    status = "retried" if correction else ("repaired" if repaired else "strict")
                    payload = choice.model_dump()
                    break
            if status == "failed":
                payload["reason"] = "No valid decision received."
        return (
            Decision(
                request_id=rid,
                person_id=p.person_id,
                household_id=p.household_id,
                effective_from_s=obs.elapsed_s,
                valid_until_s=obs.elapsed_s + 1800,
                policy_kind=self.policy_kind,
                decision_status=DecisionStatus.READY,
                reason_code=status,
                note=payload.pop("reason"),
                **payload,
            ),
            status,
            attempts,
        )

    async def decide(self, due_obs: ObservationBatch) -> DecisionBatch:
        people = sorted(due_obs.persons, key=lambda p: (p.household_id, p.person_id))
        results = await asyncio.gather(*(self._choose(due_obs, p) for p in people))
        self.coordinator_failures = []
        for p, (decision, status, attempts) in zip(people, results, strict=True):
            for keys in self._triggers(due_obs, p).values():
                self.seen.update((p.person_id, key) for key in keys)
            self.counts[status] += 1
            self.last[decision.person_id] = due_obs.elapsed_s
            if status == "failed":
                self.coordinator_failures.append(
                    {"person_id": decision.person_id, "reason_code": status, "attempts": attempts}
                )
        return DecisionBatch(
            schema_version=due_obs.schema_version,
            run_id=due_obs.run_id,
            tick_id=due_obs.tick_id,
            snapshot_id=due_obs.snapshot_id,
            elapsed_s=due_obs.elapsed_s,
            decisions=[d for d, _, _ in results],
        )

    def ingest_feedback(self, feedback: Any) -> None:
        pass  # Only committed observations and the factual store feed decisions.

    def snapshot(self) -> dict:
        return {
            "mode": self.mode.value,
            "memory_enabled": self.memory_enabled,
            "temperature": self.temperature,
            "seen": sorted(self.seen),
            "last": self.last.copy(),
            "counts": dict(self.counts),
            "seed": self.seed,
        }

    def restore(self, state: dict) -> None:
        if state.get("temperature", 0.0) != self.temperature:
            raise ValueError("Decision temperature changed at resume")
        if (state["mode"], state["memory_enabled"], state["seed"]) != (
            self.mode.value,
            self.memory_enabled,
            self.seed,
        ):
            raise ValueError("Decision mode, memory or seed changed at resume")
        self.seen = {(pid, key) for pid, key in state["seen"]}
        self.last = dict(state["last"])
        self.counts = Counter(state["counts"])
