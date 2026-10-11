"""Offline scripted OpenAI-compatible endpoint for the M5 runner.

Mirrors the test-side mock (tests/behavior/llm/mock_openai.py) but lives in
src so ``run --mode offline`` can exercise the real LLMResidentPolicy ->
LLMClient -> transport path without sockets or paid calls.
"""
from __future__ import annotations

import json
from typing import Any, Callable

import httpx


def _chat_response(tool_calls: list[dict], model: str) -> dict:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None,
                        "tool_calls": tool_calls},
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "total_tokens": 15},
    }


def _tool_call(name: str, arguments: dict) -> dict:
    return {
        "id": "call_mock",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class ScriptedEndpoint:
    """Deterministic offline endpoint; records every request body.

    ``action`` is the tool-call payload returned for every decision, e.g.
    ``{"action_type": "request_local_setpoint", "requested_value": 20.5,
    "reason": "mock"}`` or ``{"action_type": "hold", "reason": "stable"}``.
    """

    def __init__(self, action: dict | None = None,
                 model: str = "mock-model",
                 handler: Callable | None = None) -> None:
        self.action = action or {"action_type": "hold", "reason": "mock"}
        self.model = model
        self.handler = handler
        self.requests: list[dict] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            self.requests.append(body)
            if self.handler is not None:
                out = self.handler(body, request)
                if isinstance(out, httpx.Response):
                    return out
                return httpx.Response(200, json=out)
            tc = _tool_call("report_resident_control", self.action)
            return httpx.Response(200, json=_chat_response([tc], self.model))

        return httpx.MockTransport(handle)
