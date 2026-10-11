"""Multi-layer JSON decoding is bounded; eval is never used."""
from __future__ import annotations

import json

import pytest

from urban_energy.behavior.adapters.safe_json import (
    SafeJsonError,
    parse_embedded_json,
)


def test_double_encoded_json_unwraps() -> None:
    inner = {"status_summary": "ok", "energy_wh_total": 1.5}
    once = json.dumps(inner)
    twice = json.dumps(once)  # string containing JSON
    node = parse_embedded_json(twice)
    assert node["status_summary"] == "ok"


def test_depth_limit() -> None:
    deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}}
    with pytest.raises(SafeJsonError):
        parse_embedded_json(json.dumps(deep), max_depth=4)


def test_size_limit() -> None:
    with pytest.raises(SafeJsonError):
        parse_embedded_json("[" + "1," * 100 + "1]", max_chars=50)


def test_invalid_json_raises() -> None:
    with pytest.raises(SafeJsonError):
        parse_embedded_json("{not json")
    assert parse_embedded_json(None) is None
    assert parse_embedded_json("  ") is None


def test_round_limit_stops_unwrapping() -> None:
    v = {"x": 1}
    for _ in range(10):
        v = json.dumps(v)
    with pytest.raises(SafeJsonError):
        parse_embedded_json(v, max_rounds=2)
