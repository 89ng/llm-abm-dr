"""Replay transports: fast virtual clock, paced delivery, fault injection.

All transports carry the same JSONL contract (``TransportLine``) and the
``frame_end`` watermark; only *delivery order/timing* differs.  Physics and
action order are therefore transport-independent (D08).
"""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import AsyncIterator, Iterable

from ..contracts import BehaviorFrame, TransportLine, to_dict
from ..contracts.enums import TransportMessageType


def make_frame_lines(run_id: str, tick_id: int, frame: BehaviorFrame,
                     seq_start: int = 0,
                     expected: list[str] | None = None,
                     partitions: int = 1) -> list[TransportLine]:
    """Build the transport lines for one tick: ``partitions``
    ``behavior_frame`` lines followed by one ``frame_end`` watermark."""
    expected = expected if expected is not None else [
        h.household_id for h in frame.households]
    lines: list[TransportLine] = []
    seq = seq_start
    parts = max(1, partitions)
    chunks = [frame.households[i::parts] for i in range(parts)]
    for p in range(parts):
        sub = frame.model_copy(update={"households": chunks[p]})
        lines.append(TransportLine(
            message_type=TransportMessageType.BEHAVIOR_FRAME,
            event_id=f"{run_id}:tick{tick_id}:frame{p}",
            source_seq=seq, run_id=run_id, tick_id=tick_id,
            elapsed_s=frame.elapsed_s, payload=to_dict(sub)))
        seq += 1
    lines.append(TransportLine(
        message_type=TransportMessageType.FRAME_END,
        event_id=f"{run_id}:tick{tick_id}:frame_end",
        source_seq=seq, run_id=run_id, tick_id=tick_id,
        elapsed_s=frame.elapsed_s,
        expected_household_ids=expected, complete=True))
    return lines


@dataclass
class FaultSpec:
    """Reproducible fault injection; every injected action is logged."""
    seed: int = 0
    dup_prob: float = 0.0          # duplicate a delivered line (same event_id)
    delay_prob: float = 0.0        # deliver a line ``delay_ticks`` later
    delay_ticks: int = 2
    drop_prob: float = 0.0         # never deliver -> frame stalls (missing)
    reorder_window: int = 0        # deterministic shuffle window size
    p429_prob: float = 0.0         # simulated rate-limit retry (+429_ticks)
    p429_ticks: int = 1
    breakpoint_after: int | None = None  # stop delivering after N lines


@dataclass
class FaultResult:
    lines: list[TransportLine]
    fault_log: list[dict]
    truncated: bool = False        # hit breakpoint_after


def apply_faults(lines: list[TransportLine], spec: FaultSpec) -> FaultResult:
    """Deterministically perturb an ordered line stream.

    Returns the *delivery* order.  Drops are recorded in ``fault_log`` as
    ``missing``; delays/reorders keep event_ids so the collector can dedup
    and reassemble; a ``breakpoint_after`` truncates the stream (resume by
    calling again on the remaining slice -- the replayer keeps its own
    cursor).
    """
    rng = random.Random(spec.seed)
    log: list[dict] = []
    # (deliver_tick, original_index, line): deliver order key
    keyed: list[tuple[float, int, TransportLine]] = []
    for i, ln in enumerate(lines):
        tick = ln.tick_id if ln.tick_id is not None else i
        if rng.random() < spec.drop_prob:
            log.append({"fault": "drop", "event_id": ln.event_id,
                        "tick_id": tick, "effect": "missing"})
            continue
        deliver = float(tick)
        if spec.delay_prob and rng.random() < spec.delay_prob:
            d = rng.randint(1, spec.delay_ticks)
            deliver += d
            log.append({"fault": "delay", "event_id": ln.event_id,
                        "ticks": d})
        if spec.p429_prob and rng.random() < spec.p429_prob:
            deliver += spec.p429_ticks
            log.append({"fault": "http_429", "event_id": ln.event_id,
                        "ticks": spec.p429_ticks, "effect": "retry_late"})
        keyed.append((deliver, i, ln))
        if spec.dup_prob and rng.random() < spec.dup_prob:
            keyed.append((deliver + 1e-6, i, ln))
            log.append({"fault": "duplicate", "event_id": ln.event_id})
    keyed.sort(key=lambda k: (k[0], k[1]))
    out = [ln for _, _, ln in keyed]
    if spec.reorder_window > 1:
        w = spec.reorder_window
        for start in range(0, len(out), w):
            chunk = out[start:start + w]
            idx = list(range(len(chunk)))
            rng.shuffle(idx)
            for j, k in enumerate(idx):
                if j != k:
                    log.append({"fault": "reorder", "window_start": start,
                                "window_size": w})
                    break
            out[start:start + w] = [chunk[k] for k in idx]
    truncated = False
    if spec.breakpoint_after is not None:
        if len(out) > spec.breakpoint_after:
            log.append({"fault": "breakpoint",
                        "after_delivered": spec.breakpoint_after})
            out = out[:spec.breakpoint_after]
            truncated = True
    return FaultResult(lines=out, fault_log=log, truncated=truncated)


async def deliver_events(
    lines: Iterable[TransportLine],
    *,
    sim_seconds_per_wall_second: float | None = None,
    queue_size: int = 8,
    sleep=asyncio.sleep,
) -> AsyncIterator[TransportLine]:
    """Deliver lines through a bounded queue (backpressure).

    ``sim_seconds_per_wall_second=None`` is the *fast* transport: the
    producer never sleeps and ordering is preserved.  Otherwise the producer
    sleeps ``dt_sim / rate`` between tick groups -- pacing changes wall time
    only, never order or content.
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, queue_size))
    items = list(lines)
    sentinel = object()

    async def produce() -> None:
        for ln in items:
            await queue.put(ln)
        await queue.put(sentinel)

    async def produce_paced(dt_sim_s: float, rate: float) -> None:
        prev_tick = None
        for ln in items:
            if (ln.tick_id is not None and prev_tick is not None
                    and ln.tick_id != prev_tick):
                await sleep(dt_sim_s / rate)
            await queue.put(ln)
            if ln.tick_id is not None:
                prev_tick = ln.tick_id
        await queue.put(sentinel)

    if sim_seconds_per_wall_second:
        # one tick's worth of sim time is dt between consecutive tick ids;
        # derive from the lines (elapsed_s spacing)
        elapsed = [ln.elapsed_s for ln in items if ln.elapsed_s is not None]
        dt_sim = (min(b - a for a, b in zip(elapsed, elapsed[1:]) if b > a)
                  if len(set(elapsed)) > 1 else 1)
        prod = asyncio.ensure_future(
            produce_paced(float(dt_sim), sim_seconds_per_wall_second))
    else:
        prod = asyncio.ensure_future(produce())
    try:
        while True:
            item = await queue.get()
            if item is sentinel:
                break
            yield item
    finally:
        await prod
