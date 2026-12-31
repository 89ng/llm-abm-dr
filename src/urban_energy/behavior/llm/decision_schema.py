"""Strict, action-specific resident output. Only syntax may be repaired locally."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ...contracts.enums import ActionType
from ...contracts.observation import PersonObservation

_MAX_REASON_LENGTH = 600
_THINK_TAG = re.compile(r"<\s*/?\s*think\b[^>]*>", re.IGNORECASE)


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=_MAX_REASON_LENGTH)

    @field_validator("reason")
    @classmethod
    def plain_reason(cls, value: str) -> str:
        if not value.strip() or "\x00" in value or _THINK_TAG.search(value):
            raise ValueError("Give a nonblank reason without NUL or reasoning tags")
        return value


class Hold(Choice):
    action_type: Literal["hold"]


class Setpoint(Choice):
    action_type: Literal["request_local_setpoint"]
    requested_value: float = Field(ge=5, le=30)
    unit: Literal["degC"]


class ProtocolChoice(Choice):
    dr_event_id: str = Field(min_length=1)


class Accept(ProtocolChoice):
    action_type: Literal["accept_dr"]
    requested_value: float = Field(gt=0)
    unit: Literal["K"]


class Decline(ProtocolChoice):
    action_type: Literal["decline_dr"]


class Withdraw(ProtocolChoice):
    action_type: Literal["withdraw_dr"]


DecisionChoice = Annotated[
    Hold | Setpoint | Accept | Decline | Withdraw, Field(discriminator="action_type")
]
DECISION = TypeAdapter(DecisionChoice)


def decision_response_format(
    person: PersonObservation, allowed: frozenset[ActionType]
) -> dict[str, Any]:
    """Constrain generation to the current action set, in decision-first field order."""
    if not allowed:
        raise ValueError("A decision requires at least one permitted action")
    event = person.dr_event
    variants = []
    for action in sorted(allowed):
        properties: dict[str, Any] = {"action_type": {"type": "string", "const": action.value}}
        if action in (ActionType.ACCEPT_DR, ActionType.DECLINE_DR, ActionType.WITHDRAW_DR):
            properties["dr_event_id"] = (
                {"type": "string", "const": event.event_id}
                if event and event.event_id
                else {"type": "string", "minLength": 1}
            )
            if action == ActionType.ACCEPT_DR:
                reduction: dict[str, Any] = {"type": "number", "exclusiveMinimum": 0}
                if event and event.offered_delta_K and abs(event.offered_delta_K) > 0:
                    reduction["maximum"] = float(abs(event.offered_delta_K))
                properties["requested_value"] = reduction
                properties["unit"] = {"type": "string", "const": "K"}
        elif action == ActionType.REQUEST_LOCAL_SETPOINT:
            properties["requested_value"] = {"type": "number", "minimum": 5, "maximum": 30}
            properties["unit"] = {"type": "string", "const": "degC"}
        elif action != ActionType.HOLD:
            raise ValueError(f"Unsupported resident action: {action.value}")
        properties["reason"] = {"type": "string", "minLength": 1, "maxLength": _MAX_REASON_LENGTH}
        variants.append(
            {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            }
        )
    schema = variants[0] if len(variants) == 1 else {"anyOf": variants}
    return {
        "type": "json_schema",
        "json_schema": {"name": "resident_decision", "strict": True, "schema": schema},
    }


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return obj


def parse_choice(
    content: str, finish_reason: str | None, person: PersonObservation, allowed: frozenset[ActionType]
) -> tuple[DecisionChoice, bool]:
    if finish_reason != "stop" or _THINK_TAG.search(content):
        raise ValueError("Require a completed response without reasoning traces")
    text = content.strip()
    fence = re.fullmatch(r"\x60{3}(?:json)?\s*(\{.*\})\s*\x60{3}", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence[1]
    repaired = bool(fence)
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
    except json.JSONDecodeError:
        # One trailing comma before the final brace. Never synthesize fields or values.
        obj = json.loads(re.sub(r",\s*\}$", "}", text), object_pairs_hook=_unique)
        repaired = True
    choice = DECISION.validate_python(obj)
    if ActionType(choice.action_type) not in allowed:
        raise ValueError("Select one of the permitted actions")
    if isinstance(choice, ProtocolChoice):
        event = person.dr_event
        if not event or choice.dr_event_id != event.event_id:
            raise ValueError("Supply the current dr_event_id")
        if isinstance(choice, Accept) and choice.requested_value > abs(event.offered_delta_K or 0):
            raise ValueError("Reduction must not exceed offered_delta_K")
    return choice, repaired
