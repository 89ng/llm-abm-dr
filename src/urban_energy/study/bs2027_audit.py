"""Single-turn repeatability of frozen P1 decision contexts, isolated from resident state."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any, cast

from openai import OpenAIError
from openai.types.chat import completion_create_params

from ..behavior.episodes import Episode
from ..behavior.interventions import SYSTEM
from ..behavior.llm.client import _estimate_context_tokens
from ..behavior.llm.decision_schema import decision_response_format, parse_choice
from ..behavior.llm.live_budget import LiveBudget, LiveBudgetConfig, LiveBudgetExhausted
from ..behavior.llm.provider import ProviderFactory
from ..contracts import (
    ActionType,
    ComfortReference,
    ComfortState,
    DRSpec,
    PersonObservation,
)
from .gate4 import decision_policy
from .gate4_metrics import ratio, write_json

TEMPERATURES = (0.0, 0.3, 0.7)
REPEATS = tuple(range(202701, 202706))
SIZE = 200
ATTEMPTS = SIZE * len(TEMPERATURES) * len(REPEATS)


def audit_spec():
    return {
        "prompts": SIZE,
        "repeat_seeds": list(REPEATS),
        "temperatures": list(TEMPERATURES),
        "max_attempts": ATTEMPTS,
        "max_in_flight": 32,
        "attempts_per_call": 1,
    }


def context(row):
    """Only the event and feasible action set are needed to parse the frozen reply."""
    state = json.loads(row["messages"][1]["content"].split("Current state\n")[1].split("\n\n")[0])
    low, high = state["comfort_band_C"]
    person = PersonObservation(
        person_id=row["person_id"],
        household_id=row["household_id"],
        indoor_temperature_C=state["room_C"],
        comfort_reference=ComfortReference(low_C=low, high_C=high),
        comfort_state=ComfortState(),
        dr_event=DRSpec.model_validate(row["dr_event"]) if row["dr_event"] else None,
    )
    return person, frozenset(ActionType(a) for a in row["allowed"])


def validate_prompts(prompts, cohort, root: Path):
    residents = {r["runtime_agent_id"]: r for r in cohort}
    cells = Counter((p["stratum"], p["day"] == 1) for p in prompts)
    if (
        len(prompts) != SIZE
        or len(cells) != 8
        or set(cells.values()) != {25}
        or {p["person_id"] for p in prompts} != residents.keys()
        or len({p["messages"][1]["content"] for p in prompts}) != SIZE
        or not {"offer", "discomfort", "control"} <= {p["situation"] for p in prompts}
    ):
        raise ValueError("Unbalanced frozen prompts")
    saved: dict[str, dict] = {}
    for i, row in enumerate(prompts):
        pid, group = row["person_id"], row["group"]
        if group not in saved:
            saved[group] = {}
            for line in (root / group / "P1/episodes.jsonl").read_text().splitlines():
                e = Episode.model_validate_json(line)
                saved[group][e.person_id, e.evening] = e
        day = date(2025, 1, 14) + timedelta(days=row["day"])
        prior = saved[group].get((pid, day - timedelta(days=1)))
        messages = row["messages"]
        text = messages[1]["content"]
        state = json.loads(text.split("Current state\n")[1].split("\n\n")[0])
        person, allowed = context(row)
        if (
            row["prompt_id"] != f"frozen-{i:03d}"
            or row["stratum"] != residents[pid]["stratum"]
            or row["household_id"] != residents[pid]["household_id"]
            or len(messages) != 2
            or messages[0] != {"role": "system", "content": SYSTEM}
            or messages[1]["role"] != "user"
            or not state["time"].startswith(day.isoformat())
            or state.get("event") != row["dr_event"]
            or _estimate_context_tokens(messages) > 3840
            or set(json.loads(text.split("Permitted actions\n")[1])) != set(row["allowed"])
            or row["response_format"] != decision_response_format(person, allowed)
            or ("Collective" in row["stratum"] and allowed != {ActionType.HOLD})
            or (prior is not None) != (row["day"] > 1)
            or row["previous_episode"] != (prior.model_dump(mode="json") if prior else None)
            or ("Previous evening\n" in text) != bool(prior)
            or (prior and "Previous evening\n" + prior.summary() + "\n\nPermitted actions" not in text)
        ):
            raise ValueError(f"Invalid frozen prompt {i}")


def reliability(rows):
    """Missing decisions count against agreement. Never pool degrees C with kelvins."""
    by_prompt: dict[str, list] = {}
    for r in rows:
        by_prompt.setdefault(r["prompt_id"], []).append(r)
    agreement = []
    spreads: dict[str, list[float]] = {"accept_dr": [], "request_local_setpoint": []}
    for responses in by_prompt.values():
        if sorted(r["seed"] for r in responses) != list(REPEATS):
            raise ValueError("Incomplete or duplicated repeat seeds")
        votes = Counter(r["action"] for r in responses if r["action"] is not None)
        agreement.append(max(votes.values(), default=0) / len(REPEATS))
        for action, values in spreads.items():
            numbers = [r["requested_value"] for r in responses if r["action"] == action]
            if len(numbers) >= 2:
                values.append(max(numbers) - min(numbers))
    return {
        "prompts": len(by_prompt),
        "calls": len(rows),
        "strict_json_pass_rate": ratio(sum(r["status"] == "strict" for r in rows), len(rows)),
        "decision_counts": dict(Counter(r["status"] for r in rows)),
        "modal_action_agreement_rate": fmean(agreement) if agreement else None,
        "unanimous_rate": ratio(agreement.count(1.0), len(agreement)),
        "requested_value_spread": {
            k: {
                "unit": "K" if k == "accept_dr" else "degC",
                "eligible_prompts": len(v),
                "mean_range": fmean(v) if v else None,
                "maximum_range": max(v, default=None),
            }
            for k, v in spreads.items()
        },
    }


async def _repeat(client, row, temperature, seed):
    key = f"frozen:{row['prompt_id']}:{temperature}:{seed}"
    result = {
        "prompt_id": row["prompt_id"],
        "temperature": temperature,
        "seed": seed,
        "stratum": row["stratum"],
        "situation": row["situation"],
        "actionable": len(row["allowed"]) > 1,
        "status": "failed",
        "action": None,
        "requested_value": None,
        "received": False,
    }
    try:
        reply = await client.complete(
            row["messages"],
            temperature=temperature,
            seed=seed,
            max_tokens=256,
            max_attempts=1,
            response_format=cast(completion_create_params.ResponseFormat, row["response_format"]),
            request_id=key,
        )
        result["received"] = True
        choice, repaired = parse_choice(reply.content or "", reply.stats.finish_reason, *context(row))
    except (OpenAIError, TimeoutError, LiveBudgetExhausted, ValueError) as exc:
        result["error"] = type(exc).__name__
    else:
        result.update(
            status="repaired" if repaired else "strict",
            action=choice.action_type,
            requested_value=getattr(choice, "requested_value", None),
        )
    return result


async def run_audit(prompts, folder: Path, *, authorized: bool):
    if not authorized or len(prompts) != SIZE:
        raise ValueError("Required authorized loopback and 200 validated prompts")
    folder.mkdir(exist_ok=False)
    budget = LiveBudget(
        LiveBudgetConfig(
            max_attempts=ATTEMPTS,
            max_input_tokens=ATTEMPTS * 3840,
            max_output_tokens=ATTEMPTS * 256,
            wall_seconds=7200,
            state_path=str(folder / "budget.json"),
        ),
        exclusive=True,
    )
    started = time.monotonic()
    temperatures: dict[str, Any] = {}
    received = 0
    cfg = dict(decision_policy("")["llm"], max_attempts=1)
    try:
        client = ProviderFactory.create(
            cfg,
            {"authorized": authorized, "budget": budget, "metrics": budget},
            frozen_audit=True,
        )
        async with client:
            with (folder / "requests.jsonl").open("x") as stream:
                for t in TEMPERATURES:
                    results = []
                    tasks = [(row, seed) for seed in REPEATS for row in prompts]
                    for first in range(0, len(tasks), 32):
                        batch = await asyncio.gather(
                            *(_repeat(client, row, t, seed) for row, seed in tasks[first : first + 32])
                        )
                        for result in batch:
                            received += int(result["received"])
                            stream.write(json.dumps(result, allow_nan=False) + "\n")
                        stream.flush()
                        results.extend(batch)
                    temperatures[str(t)] = {
                        **reliability(results),
                        "actionable_only": reliability([r for r in results if r["actionable"]]),
                        "by_stratum": {
                            s: reliability([r for r in results if r["stratum"] == s])
                            for s in sorted({r["stratum"] for r in results})
                        },
                    }
                    write_json(folder / "temperatures.json", temperatures)
        summary = budget.summary()
        return {
            "temperatures": temperatures,
            "budget": summary,
            "wall_s": time.monotonic() - started,
            "responses_received": received,
            "completed": received == summary["attempts"] == ATTEMPTS and not summary["stopped_reason"],
            "method": "Modal action count / 5, averaged across prompts. Ranges require two numeric choices of the same action.",
        }
    finally:
        budget.close()
