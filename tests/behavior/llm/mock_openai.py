"""In-process mock for an OpenAI-compatible chat completions endpoint.

Used with ``httpx.MockTransport`` — no sockets, no real API. The handler is
an async callable receiving the parsed JSON body and returning either an
``httpx.Response`` or a coroutine delay/exception. Requests are recorded
(body only; tests may assert on payload contents).
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import httpx


def chat_response(
    content: str | None = "hello",
    *,
    tool_calls: list[dict] | None = None,
    model: str = "mock-model",
    finish_reason: str | None = None,
    usage: dict | None = None,
) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
        if finish_reason is None:
            finish_reason = "tool_calls"
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason or "stop",
                "message": message,
            }
        ],
        "usage": usage
        or {
            "prompt_tokens": 12,
            "completion_tokens": 7,
            "total_tokens": 19,
            "prompt_tokens_details": {"cached_tokens": 3},
        },
    }


def tool_call(name: str, arguments: dict | str) -> dict:
    return {
        "id": "call_mock",
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments
            if isinstance(arguments, str)
            else json.dumps(arguments),
        },
    }


def error_response(status: int, message: str = "boom", retry_after: float | None = None) -> httpx.Response:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    return httpx.Response(
        status,
        json={"error": {"message": message, "type": "mock_error"}},
        headers=headers,
    )


class ScriptedEndpoint:
    """Scriptable request handler for httpx.MockTransport.

    ``handler(body, request) -> httpx.Response | dict``
    If a dict is returned it is wrapped in a 200 JSON response.
    """

    def __init__(
        self,
        handler: Callable[[dict, httpx.Request], Any] | None = None,
    ) -> None:
        self.handler = handler or (lambda body, req: chat_response())
        self.requests: list[dict] = []
        self.raw_requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.requests.append(body)
        self.raw_requests.append(request)
        result = self.handler(body, request)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result)
