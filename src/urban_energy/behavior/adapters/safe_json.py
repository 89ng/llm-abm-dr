"""Depth- and size-bounded JSON decoding for multi-layer encoded fields.

The archived traces embed JSON inside JSON inside CSV (``status``/``profile``
columns).  Per docs/handoff/05_REPLAY_TESTING.md these must be parsed with an
explicit size/depth limit and never with ``eval``/``exec``.
"""
from __future__ import annotations

import json
from typing import Any

DEFAULT_MAX_CHARS = 2_000_000
DEFAULT_MAX_DEPTH = 8
DEFAULT_MAX_ROUNDS = 4  # how many nested JSON-string layers to unwrap


class SafeJsonError(ValueError):
    """Raised when a field exceeds the decode budget or is not JSON."""


def _depth(node: Any, level: int = 0) -> int:
    if isinstance(node, dict):
        if not node:
            return level + 1
        return max(_depth(v, level + 1) for v in node.values())
    if isinstance(node, (list, tuple)):
        if not node:
            return level + 1
        return max(_depth(v, level + 1) for v in node)
    return level + 1


def _loads_one(text: str, max_chars: int) -> Any:
    if len(text) > max_chars:
        raise SafeJsonError(
            f"JSON payload of {len(text)} chars exceeds limit {max_chars}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SafeJsonError(f"invalid JSON: {exc}") from exc


def parse_embedded_json(
    raw: str | None,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> Any:
    """Parse a possibly multi-layer JSON string.

    Each round: ``json.loads`` the current payload; while the result is itself
    a ``str`` that looks like JSON (starts with ``{`` or ``[``), unwrap another
    layer, up to ``max_rounds``.  Returns ``None`` for empty/blank input.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    node: Any = None
    rounds = 0
    while rounds < max_rounds:
        node = _loads_one(text, max_chars)
        rounds += 1
        if isinstance(node, str):
            nxt = node.strip()
            if nxt[:1] in ("{", "[", '"'):
                text = nxt
                continue
        break
    if isinstance(node, str) and node.strip()[:1] in ("{", "[", '"'):
        raise SafeJsonError(
            f"still a JSON string after {max_rounds} unwrap rounds")
    if _depth(node) > max_depth:
        raise SafeJsonError(
            f"decoded JSON depth exceeds limit {max_depth}")
    return node


def numeric_field(node: Any, key: str) -> float | None:
    """Best-effort float extraction used only for *diagnostic* fields such as
    the cumulative ``energy_wh_total`` counters.  Callers must not feed the
    result back into per-step energy accounting."""
    if not isinstance(node, dict):
        return None
    v = node.get(key)
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None
