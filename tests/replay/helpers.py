from __future__ import annotations

import asyncio
from pathlib import Path

SYNTH = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "synthetic"


def run(coro):
    return asyncio.run(coro)


class InstantSleep:
    """Deterministic stand-in for asyncio.sleep: records requested delays
    without consuming wall time."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)
