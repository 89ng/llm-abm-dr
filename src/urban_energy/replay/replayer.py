"""Replayer: drives a ``BehaviorSource`` through a transport into a
``FrameCollector`` and records the committed JSONL + manifest.

``archived_trace`` mode only *records* feedback (the trajectory never
changes).  Closed-loop wiring lives in :mod:`runner`.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import CONTRACT_VERSION, TransportLine, to_json
from .collector import FrameCollector, IngestStatus
from .transport import FaultSpec, apply_faults, deliver_events, make_frame_lines


@dataclass
class ReplayConfig:
    run_id: str
    dt_s: int = 300
    horizon_s: int | None = None        # default: source horizon
    transport: str = "fast"             # fast | paced | fault
    sim_seconds_per_wall_second: float | None = None
    queue_size: int = 8
    fault: FaultSpec | None = None
    partitions_per_tick: int = 1
    final_hold_s: int = 600             # declared; must match source config
    id_namespace: str | None = None
    sleep: Any = None                   # injectable for tests


@dataclass
class ReplayResult:
    collector: FrameCollector
    lines_emitted: int
    fault_log: list[dict]
    truncated: bool
    manifest: dict


class Replayer:
    """Produces per-tick ``behavior_frame`` + ``frame_end`` lines and feeds
    them through the configured transport to the collector."""

    def __init__(self, source: Any, config: ReplayConfig,
                 collector: FrameCollector | None = None) -> None:
        self.source = source
        self.config = config
        self.collector = collector or FrameCollector(run_id=config.run_id)
        self._next_tick = 0
        self.fault_log: list[dict] = []
        self.truncated = False

    # -- event production -------------------------------------------------
    async def produce(self) -> list[TransportLine]:
        """Emit all remaining ticks in simulation order."""
        cfg = self.config
        horizon = cfg.horizon_s if cfg.horizon_s is not None \
            else getattr(self.source, "horizon_s", 0)
        lines: list[TransportLine] = []
        seq = 0
        t = self._next_tick
        while t * cfg.dt_s < horizon:
            frame = await self.source.frame(t * cfg.dt_s, cfg.dt_s)
            batch = make_frame_lines(cfg.run_id, t, frame, seq,
                                     partitions=cfg.partitions_per_tick)
            seq += len(batch)
            lines.extend(batch)
            t += 1
        self._next_tick = t
        return lines

    # -- transport ---------------------------------------------------------
    async def run(self, lines: list[TransportLine] | None = None) -> ReplayResult:
        cfg = self.config
        if lines is None:
            lines = await self.produce()
        emitted = len(lines)
        if cfg.transport == "fault":
            if cfg.fault is None:
                raise ValueError("transport=fault requires config.fault")
            res = apply_faults(lines, cfg.fault)
            self.fault_log.extend(res.fault_log)
            self.truncated = res.truncated
            delivered = res.lines
        else:
            delivered = lines
        rate = (cfg.sim_seconds_per_wall_second
                if cfg.transport == "paced" else None)
        sleep = cfg.sleep or asyncio.sleep
        async for ln in deliver_events(delivered,
                                       sim_seconds_per_wall_second=rate,
                                       queue_size=cfg.queue_size,
                                       sleep=sleep):
            self.collector.ingest(ln)
        return ReplayResult(
            collector=self.collector, lines_emitted=emitted,
            fault_log=list(self.fault_log), truncated=self.truncated,
            manifest=self.manifest(emitted))

    # -- manifest / checkpoint ---------------------------------------------
    def manifest(self, lines_emitted: int | None = None) -> dict:
        cfg = self.config
        src_run = getattr(cfg, "source_run_id", None) or \
            getattr(self.source, "config", None) and \
            getattr(self.source.config, "source_run_id", None)
        coverage_s = (self.collector.commits[-1].elapsed_s
                      + self.collector.commits[-1].dt_s
                      if self.collector.commits else 0)
        return {
            "schema_version": CONTRACT_VERSION,
            "run_id": cfg.run_id,
            "transport": cfg.transport,
            "dt_s": cfg.dt_s,
            "horizon_s": cfg.horizon_s,
            "final_hold_s": cfg.final_hold_s,
            "interval_semantics": "snapshot_controls_following",
            "coverage_s": coverage_s,
            "source_run_id": src_run,
            "id_namespace": cfg.id_namespace,
            "sim_seconds_per_wall_second": cfg.sim_seconds_per_wall_second,
            "lines_emitted": lines_emitted,
            "ticks_committed": self.collector.n_commits_total,
            "duplicates_seen": self.collector.duplicates,
            "rejected_writes": list(self.collector.rejected),
            "fault_log": self.fault_log,
        }

    def snapshot(self) -> dict:
        return {"next_tick": self._next_tick,
                "source": self.source.snapshot(),
                "collector": self.collector.snapshot(),
                "config_run_id": self.config.run_id}

    def restore(self, state: dict) -> None:
        if state.get("config_run_id") != self.config.run_id:
            raise ValueError("replayer snapshot run_id mismatch")
        self._next_tick = int(state["next_tick"])
        self.source.restore(state["source"])
        self.collector.restore(state["collector"])
