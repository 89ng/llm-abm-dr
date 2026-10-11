"""Deterministic, order-independent RNG streams for survey_feedback_v0.

Seeds are derived from (base_seed, replicate_id, entity_id, purpose[, extra])
via SHA-256, never from task/API completion order or a shared global RNG.
Each (entity, purpose) pair owns an independent numpy Generator whose full
bit-generator state is captured in policy snapshots (acceptance B07).
"""
from __future__ import annotations

import hashlib
import json
from typing import Iterable

import numpy as np

# Independent draw purposes required by docs/handoff/09 (fixed list, do not
# silently extend: adding a purpose changes seed derivation semantics).
PURPOSE_TRAITS = "traits"
PURPOSE_DR_EVENT = "dr_event"
PURPOSE_COMFORT_HAZARD = "comfort_hazard"
PURPOSE_ADJUSTMENT = "adjustment"

KNOWN_PURPOSES = (
    PURPOSE_TRAITS,
    PURPOSE_DR_EVENT,
    PURPOSE_COMFORT_HAZARD,
    PURPOSE_ADJUSTMENT,
)

_SEED_DOMAIN = "survey_feedback_v0.rng.v1"


def _encode_stream_key(entity: str, purpose: str, extra: str | None) -> str:
    """Unambiguous snapshot key for one (entity, purpose, extra) stream.

    A JSON tuple is delimiter-safe for arbitrary ids — the legacy
    "entity|purpose|extra" format corrupted on "|" inside an entity id and
    conflated ``extra=""`` with ``extra=None`` (both restore as None but
    derive different seeds, so the resumed stream would diverge).
    """
    return json.dumps([entity, purpose, extra])


def _decode_stream_key(key: str) -> tuple[str, str, str | None]:
    """Inverse of :func:`_encode_stream_key`; also reads the legacy
    pipe-joined format so snapshots written before this fix still restore."""
    if key.startswith("["):
        try:
            entity, purpose, extra = json.loads(key)
            return str(entity), str(purpose), extra
        except (json.JSONDecodeError, ValueError):
            pass  # legacy key whose entity id happens to start with "["
    entity, purpose, extra = key.split("|", 2)
    return entity, purpose, extra or None


def derive_seed(
    base_seed: int,
    replicate_id: str,
    entity_id: str,
    purpose: str,
    extra: str | None = None,
) -> int:
    """Derive a stable uint64 seed for one (entity, purpose[, extra]) stream.

    The same inputs always produce the same seed regardless of call order,
    batching or concurrency level.
    """
    parts = [_SEED_DOMAIN, str(base_seed), replicate_id, entity_id, purpose]
    if extra is not None:
        parts.append(extra)
    key = "|".join(parts)
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little")


class RngRegistry:
    """Lazily-created independent streams keyed by (entity, purpose, extra).

    Laziness is safe: the seed depends only on the key, so a stream created on
    first use yields identical draws no matter when the first use happens.
    """

    def __init__(self, base_seed: int, replicate_id: str) -> None:
        self.base_seed = int(base_seed)
        self.replicate_id = replicate_id
        self._streams: dict[tuple[str, str, str | None], np.random.Generator] = {}

    def stream(
        self, entity_id: str, purpose: str, extra: str | None = None
    ) -> np.random.Generator:
        if purpose not in KNOWN_PURPOSES:
            raise ValueError(f"unknown rng purpose {purpose!r}")
        key = (entity_id, purpose, extra)
        gen = self._streams.get(key)
        if gen is None:
            seed = derive_seed(
                self.base_seed, self.replicate_id, entity_id, purpose, extra
            )
            gen = np.random.Generator(np.random.PCG64(seed))
            self._streams[key] = gen
        return gen

    def draw_uniform(
        self, entity_id: str, purpose: str, extra: str | None = None
    ) -> float:
        return float(self.stream(entity_id, purpose, extra).random())

    def draw_interval(
        self,
        entity_id: str,
        purpose: str,
        lo: float,
        hi: float,
        extra: str | None = None,
    ) -> float:
        if hi <= lo:
            return float(lo)
        return lo + (hi - lo) * self.draw_uniform(entity_id, purpose, extra)

    def draw_category(
        self,
        entity_id: str,
        purpose: str,
        distribution: dict[str, float],
        extra: str | None = None,
    ) -> str:
        """Draw one category from a normalized distribution.

        ``distribution`` must already be validated/normalized (see
        profiles._validated_distribution). Iteration uses sorted keys so the
        draw is independent of dict insertion order.
        """
        if not distribution:
            raise ValueError("empty categorical distribution")
        u = self.draw_uniform(entity_id, purpose, extra)
        cum = 0.0
        keys = sorted(distribution)
        for k in keys:
            cum += float(distribution[k])
            if u < cum:
                return k
        return keys[-1]

    def snapshot_state(self) -> dict:
        """Serializable snapshot of every created stream's bit-generator state."""
        out: dict[str, dict] = {}
        for (entity, purpose, extra), gen in sorted(
            self._streams.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "")
        ):
            out[_encode_stream_key(entity, purpose, extra)] = \
                gen.bit_generator.state
        return out

    def restore_state(self, state: dict) -> None:
        self._streams = {}
        for key, bit_state in state.items():
            entity, purpose, extra = _decode_stream_key(key)
            seed = derive_seed(self.base_seed, self.replicate_id, entity, purpose, extra)
            gen = np.random.Generator(np.random.PCG64(seed))
            gen.bit_generator.state = bit_state
            self._streams[(entity, purpose, extra)] = gen
