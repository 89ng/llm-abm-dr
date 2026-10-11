"""JSON / JSONL serialization for contract messages and transport lines."""
from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from .base import ContractModel
from .behavior_frame import BehaviorFrame
from .enums import TransportMessageType


def to_json(obj: BaseModel | dict) -> str:
    if isinstance(obj, BaseModel):
        return obj.model_dump_json(by_alias=False)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def to_dict(obj: BaseModel) -> dict[str, Any]:
    return obj.model_dump(mode="json")


def dumps_jsonl(records: list[BaseModel | dict]) -> str:
    return "\n".join(to_json(r) for r in records) + "\n"


def parse_model(model: type[BaseModel], data: str | bytes | dict) -> BaseModel:
    if isinstance(data, dict):
        return model.model_validate(data)
    return model.model_validate_json(data)


class TransportLine(ContractModel):
    """One line of the replay transport JSONL.

    A frame_end watermark declares that all expected households/partitions for
    the tick have arrived; the coordinator must not advance on partial input."""

    message_type: TransportMessageType
    event_id: str
    source_seq: int
    run_id: str | None = None
    tick_id: int | None = None
    elapsed_s: int | None = None
    expected_household_ids: list[str] | None = None
    complete: bool | None = None
    payload: dict | None = None

    def behavior_frame(self) -> BehaviorFrame:
        if self.message_type != TransportMessageType.BEHAVIOR_FRAME:
            raise ValueError("not a behavior_frame line")
        if self.payload is None:
            raise ValueError("behavior_frame line missing payload")
        return BehaviorFrame.model_validate(self.payload)


def parse_transport_line(line: str | bytes | dict) -> TransportLine:
    return parse_model(TransportLine, line)  # type: ignore[return-value]


def read_jsonl(path: str) -> list[dict]:
    out: list[dict] = []
    with open(path, "r", encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if ln:
                out.append(json.loads(ln))
    return out
