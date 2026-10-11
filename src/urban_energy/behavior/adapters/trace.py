"""Archived LLM trace CSV -> ``BehaviorSource`` (``archived_trace``).

Time model (docs/handoff/05_REPLAY_TESTING.md)::

    source_absolute_s = day * 86400 + t          # t is within-day seconds
    elapsed_s         = source_absolute_s - source_origin_s   # origin 28801

Each snapshot controls the *following* interval (compat convention
``interval_semantics="snapshot_controls_following"``); the last snapshot gets
the explicitly declared ``final_hold_s`` (default 600 s) -- without that
declaration a 288-snapshot 48 h file covers only 172 200 s, not 172 800 s.

The four files rand48 / result16h / result24h / result48h are *separate*
source runs on (partly) the same ID grid but with different actions: they get
distinct ``source_run_id`` values and are never concatenated nor used to fill
each other's missing columns.  ``rand48.csv`` has no lng/lat/status/profile
columns; the adapter records which optional columns the file actually had.

status/profile are multi-layer JSON strings: parsed only via
:mod:`safe_json` (bounded, no eval) and only for diagnostics -- the embedded
``energy_wh_*`` fields are *cumulative* counters and are never added into
per-interval energy.

Gap / stall semantics (declared)
--------------------------------
A household row is *never* omitted from a frame: every trace agent emits one
``HouseholdBehavior`` per ``frame()`` call.  Three distinct situations are
flagged explicitly so downstream consumers (M5 runner, audits) can tell real
source data from filled data:

- ``trace_gap_hold`` -- the bin's winning source interval extends past the
  agent's nominal snapshot step, i.e. a missing source row was bridged by
  holding the previous snapshot (the declared ``final_hold_s`` tail beyond
  the nominal step is flagged the same way).  Occupancy/activity are still
  emitted from the held value.
- ``trace_gap_no_source_rows`` -- the requested bin has *zero* source
  coverage before the agent's last covered interval (e.g. it starts before
  the agent's first snapshot).  The row is emitted with
  ``activity_code="unknown"`` + ``presence_unknown_assumed_home``.
- ``trace_beyond_horizon`` -- the bin extends past the agent's last covered
  interval (source exhausted, incl. past the declared ``final_hold_s``).
  Nothing is extrapolated; the uncovered part resolves to ``unknown``.

Checkpoint / determinism (declared)
-----------------------------------
``frame()`` is a pure function of ``(elapsed_s, dt_s)`` over the series built
by ``reset()`` -- no wall-clock, RNG, or call-order dependence.
``_cursor_s`` is informational bookkeeping (end of the last emitted frame);
``frame()`` never reads it, so out-of-order and repeated calls -- including
``elapsed_s`` moving *backward* after ``restore()`` -- return byte-identical
``BehaviorFrame`` payloads for the same interval.  ``snapshot()`` captures
``cursor_s`` plus integrity keys (run_id, agents, horizon, source meta,
legacy-fallback agent set); ``restore()`` requires a prior ``reset()`` and
verifies those keys so a checkpoint cannot silently land on a different
file/mapping.
"""
from __future__ import annotations

import csv
import hashlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ...contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    HouseholdBehavior,
    OccupancySemantics,
    SourceKind,
)
from .activity_map import ActivityMapper
from .safe_json import SafeJsonError, numeric_field, parse_embedded_json
from .timegrid import IntervalValue, resample_bin

OPTIONAL_COLS = ("lng", "lat", "parent_id", "status", "profile")


@dataclass(frozen=True)
class TraceSnapshot:
    agent_id: str
    day: int
    t_s: int
    absolute_s: int
    elapsed_s: int
    action: str
    row_index: int
    parent_id: str | None = None


@dataclass
class TraceAdapterConfig:
    path: str | Path
    source_run_id: str
    source_origin_s: int = 28_801
    final_hold_s: int = 600
    interval_semantics: str = "snapshot_controls_following"
    # agent_id -> household_id; when empty a declared legacy fallback
    # "legacy_agent_<id>" is used and flagged in mapping_provenance.
    agent_to_household: dict[str, str] | None = None
    agent_to_building: dict[str, str] | None = None
    parse_status_diagnostics: bool = False
    mapper: ActivityMapper | None = None


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_trace_csv(path: str | Path, source_origin_s: int = 28_801
                   ) -> tuple[list[TraceSnapshot], dict]:
    """Load one archived trace CSV; returns snapshots sorted by
    (agent, absolute_s) plus meta about present columns."""
    path = Path(path)
    snaps: list[TraceSnapshot] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        for required in ("id", "day", "t", "action"):
            if required not in cols:
                raise ValueError(f"{path.name}: missing column {required!r}")
        for i, row in enumerate(reader):
            day = int(row["day"])
            t = int(row["t"])
            absolute = day * 86_400 + t
            snaps.append(TraceSnapshot(
                agent_id=row["id"], day=day, t_s=t, absolute_s=absolute,
                elapsed_s=absolute - source_origin_s,
                action=row["action"] or "", row_index=i,
                parent_id=(row.get("parent_id") or None),
            ))
    snaps.sort(key=lambda s: (s.agent_id, s.absolute_s))
    meta = {
        "path": str(path),
        "sha256": sha256_file(path),
        "columns": cols,
        "optional_columns_present": [c for c in OPTIONAL_COLS if c in cols],
        "n_rows": len(snaps),
    }
    return snaps, meta


def iter_status_rows(path: str | Path) -> Iterable[tuple[int, dict]]:
    """Yield (csv_row_index, parsed_status) for diagnostics.

    Uses bounded multi-layer JSON parsing; failures raise SafeJsonError so
    callers can count them instead of guessing.
    """
    with open(path, newline="", encoding="utf-8") as fh:
        for i, row in enumerate(csv.DictReader(fh)):
            if not row.get("status"):
                continue
            yield i, parse_embedded_json(row["status"])


class ArchivedTraceSource:
    """``contracts.BehaviorSource`` over one archived trace file.

    Occupancy model (declared assumption): the trace tracks a single
    representative agent per household, so ``occupants_present``/``sleeping``
    are 0/1 counts for that agent only (``occupancy_semantics=count`` with
    flag ``occupancy_count_tracked_agent_only``).  Presence/sleep are inferred
    from the mapped ``activity_code``; ``unknown`` activities assume home and
    carry flag ``presence_unknown_assumed_home``.
    """

    source_kind = SourceKind.ARCHIVED_TRACE

    def __init__(self, config: TraceAdapterConfig) -> None:
        self.config = config
        self.mapper = config.mapper or ActivityMapper()
        self._snaps: list[TraceSnapshot] = []
        self._meta: dict = {}
        self._series: dict[str, list[IntervalValue]] = {}
        self._presence: dict[str, list[IntervalValue]] = {}
        self._sleeping: dict[str, list[IntervalValue]] = {}
        # per-agent [lo, hi) regions where a held snapshot value bridges
        # source rows missing at the nominal step (flag "trace_gap_hold")
        self._gap_hold: dict[str, list[tuple[int, int]]] = {}
        self._agent_end_s: dict[str, int] = {}
        self._horizon_s = 0
        self._run_id = "uninitialized"
        self._cursor_s = 0
        self._agents: list[str] = []
        self._a2h: dict[str, str] = {}
        self._a2b: dict[str, str] = {}
        self.diagnostics: dict = {}

    # -- BehaviorSource --------------------------------------------------
    def reset(self, run_config: Any = None, entity_map: Any = None) -> None:
        cfg = self.config
        self._snaps, self._meta = load_trace_csv(cfg.path, cfg.source_origin_s)
        a2h = dict(cfg.agent_to_household or {})
        a2b = dict(cfg.agent_to_building or {})
        if entity_map:
            # entity_map may supply runtime mappings (e.g. from crosswalk)
            a2h.update(getattr(entity_map, "agent_to_household", {}) or
                       (entity_map.get("agent_to_household", {})
                        if isinstance(entity_map, dict) else {}))
            a2b.update(getattr(entity_map, "agent_to_building", {}) or
                       (entity_map.get("agent_to_building", {})
                        if isinstance(entity_map, dict) else {}))
        self._a2h = a2h
        self._a2b = a2b
        # reset() must be idempotent: clear all derived per-source state so a
        # reused instance cannot leak horizon/series/gaps from a previous
        # (possibly different) file
        self._series = {}
        self._presence = {}
        self._sleeping = {}
        self._gap_hold = {}
        self._agent_end_s = {}
        self._horizon_s = 0
        agents = sorted({s.agent_id for s in self._snaps},
                        key=lambda x: (len(x), x))
        for agent in agents:
            rows = [s for s in self._snaps if s.agent_id == agent]
            acts: list[IntervalValue] = []
            pres: list[IntervalValue] = []
            slps: list[IntervalValue] = []
            gaps: list[tuple[int, int]] = []
            # nominal source step = modal positive delta between consecutive
            # snapshots; a kept interval longer than that is a *hold* bridging
            # missing source rows (or the declared final_hold_s tail)
            deltas = [rows[i + 1].elapsed_s - rows[i].elapsed_s
                      for i in range(len(rows) - 1)]
            positive = [d for d in deltas if d > 0]
            nominal_step = (Counter(positive).most_common(1)[0][0]
                            if positive else cfg.final_hold_s)
            for i, s in enumerate(rows):
                end = (rows[i + 1].elapsed_s if i + 1 < len(rows)
                       else s.elapsed_s + cfg.final_hold_s)
                if end <= s.elapsed_s:
                    # duplicate/retrograde timestamp: the later row wins; the
                    # earlier snapshot is dropped (data issue surfaces in
                    # coverage / gap-hold flags)
                    continue
                if end - s.elapsed_s > nominal_step:
                    gaps.append((s.elapsed_s + nominal_step, end))
                m = self.mapper.map(s.action)
                acts.append(IntervalValue(s.elapsed_s, end, m.code))
                pres.append(IntervalValue(s.elapsed_s, end, m.presence))
                slps.append(IntervalValue(
                    s.elapsed_s, end, m.code == "sleep" and m.presence == "home"))
            self._series[agent] = acts
            self._presence[agent] = pres
            self._sleeping[agent] = slps
            self._gap_hold[agent] = gaps
            self._agent_end_s[agent] = acts[-1].end_s if acts else 0
            self._horizon_s = max(self._horizon_s,
                                  acts[-1].end_s if acts else 0)
        self._agents = agents
        self._run_id = getattr(run_config, "run_id", None) or (
            run_config.get("run_id") if isinstance(run_config, dict) else None
        ) or cfg.source_run_id
        self._cursor_s = 0

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        """Emit the frame for ``[elapsed_s, elapsed_s + dt_s)``.

        Pure function of the interval over the ``reset()`` series: repeated
        or out-of-order calls (e.g. ``elapsed_s`` moving backward after
        ``restore()``) return identical payloads.  Rows are never omitted;
        gap/hold conditions are reported via ``quality_flags`` (see module
        docstring).  ``elapsed_s < 0`` is rejected explicitly.
        """
        if not self._snaps:
            raise RuntimeError("ArchivedTraceSource.frame before reset()")
        if dt_s <= 0:
            raise ValueError("dt_s must be > 0")
        if elapsed_s < 0:
            raise ValueError("elapsed_s must be >= 0 "
                             "(before source_origin_s is out of range)")
        cfg = self.config
        end_s = elapsed_s + dt_s
        households: list[HouseholdBehavior] = []
        for agent in self._agents:
            act = resample_bin(self._series[agent], elapsed_s,
                               end_s, "categorical")
            pres = resample_bin(self._presence[agent], elapsed_s,
                                end_s, "categorical")
            slp = resample_bin(self._sleeping[agent], elapsed_s,
                               end_s, "boolean")
            flags: list[str] = ["occupancy_count_tracked_agent_only",
                                "presence_inferred_from_activity"]
            if act.coverage < 1.0:
                flags.append("activity_partial_coverage")
            if act.value in (None, "unknown"):
                flags.append("activity_unknown")
            if any(lo < end_s and hi > elapsed_s
                   for lo, hi in self._gap_hold.get(agent, ())):
                # winning value is a hold bridging missing source rows
                flags.append("trace_gap_hold")
            if end_s > self._agent_end_s.get(agent, 0):
                flags.append("trace_beyond_horizon")
            elif act.coverage == 0.0:
                flags.append("trace_gap_no_source_rows")
            presence = pres.value if pres.value in ("home", "away") else "unknown"
            if presence == "unknown":
                flags.append("presence_unknown_assumed_home")
            at_home = presence != "away"  # declared default: unknown -> home
            present = 1 if at_home else 0
            sleeping = 1 if (at_home and slp.value is True) else 0
            households.append(HouseholdBehavior(
                household_id=self._a2h.get(agent, f"legacy_agent_{agent}"),
                building_id=self._a2b.get(agent),
                occupants_present=present,
                occupants_sleeping=sleeping,
                household_occupied=bool(present),
                household_sleeping=bool(sleeping),
                occupancy_semantics=OccupancySemantics.COUNT,
                activity_code=act.value if isinstance(act.value, str) else "unknown",
                quality_flags=flags,
                mapping_provenance=(
                    f"{cfg.source_run_id};{self.mapper.version};"
                    f"{cfg.interval_semantics};final_hold_s={cfg.final_hold_s}"),
            ))
        frame = BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self._run_id,
            tick_id=int(elapsed_s // dt_s), elapsed_s=elapsed_s, dt_s=dt_s,
            source_kind=self.source_kind, source_run_id=cfg.source_run_id,
            households=households,
        )
        self._cursor_s = end_s
        return frame

    def snapshot(self) -> dict:
        """Checkpoint the source position plus integrity keys.

        The frame series itself is immutable after ``reset()`` and fully
        re-derived by a fresh ``reset()`` on the same file, so the snapshot
        only needs the cursor -- but it also carries ``run_id``, ``agents``,
        ``horizon_s``, source ``meta`` (incl. file sha256) and the set of
        agents on the ``legacy_agent_*`` household fallback, so ``restore()``
        can *verify* the checkpoint landed on the same file/mapping instead
        of silently resuming on wrong data.
        """
        return {
            "source_run_id": self.config.source_run_id,
            "run_id": self._run_id,
            "cursor_s": self._cursor_s,
            "horizon_s": self._horizon_s,
            "agents": list(self._agents),
            "legacy_fallback_agents": [a for a in self._agents
                                       if a not in self._a2h],
            "meta": {k: list(v) if isinstance(v, list) else v
                     for k, v in self._meta.items()},
        }

    def restore(self, state: dict) -> None:
        """Restore a ``snapshot()`` after ``reset()``.

        Raises ``RuntimeError`` before ``reset()`` (there is no series to
        resume over) and ``ValueError`` when the snapshot's integrity keys do
        not match the loaded source -- including ``run_id``, agent set,
        horizon, file sha256/row count and the legacy-fallback agent set.
        Keys absent from older snapshots are skipped, not required.
        """
        if not self._snaps:
            raise RuntimeError("ArchivedTraceSource.restore before reset()")
        if state.get("source_run_id") != self.config.source_run_id:
            raise ValueError("snapshot source_run_id mismatch: "
                             f"{state.get('source_run_id')!r} != "
                             f"{self.config.source_run_id!r}")
        if "run_id" in state and state["run_id"] != self._run_id:
            raise ValueError("snapshot run_id mismatch: "
                             f"{state['run_id']!r} != {self._run_id!r}")
        if "agents" in state and list(state["agents"]) != self._agents:
            raise ValueError("snapshot agent set mismatch "
                             "(different trace file?)")
        if "horizon_s" in state and int(state["horizon_s"]) != self._horizon_s:
            raise ValueError("snapshot horizon_s mismatch: "
                             f"{state['horizon_s']} != {self._horizon_s}")
        meta = state.get("meta") or {}
        for key in ("sha256", "n_rows"):
            if key in meta and meta[key] != self._meta.get(key):
                raise ValueError(f"snapshot meta {key} mismatch "
                                 "(source file changed since checkpoint?)")
        if "legacy_fallback_agents" in state:
            current = [a for a in self._agents if a not in self._a2h]
            if list(state["legacy_fallback_agents"]) != current:
                raise ValueError("snapshot household-mapping state mismatch "
                                 "(entity_map/agent_to_household changed)")
        cursor = int(state.get("cursor_s", 0))
        if cursor < 0:
            raise ValueError("snapshot cursor_s must be >= 0")
        self._cursor_s = cursor

    # -- diagnostics -----------------------------------------------------
    @property
    def horizon_s(self) -> int:
        return self._horizon_s

    @property
    def agents(self) -> list[str]:
        return list(self._agents)

    @property
    def meta(self) -> dict:
        return dict(self._meta)

    def status_diagnostics(self) -> dict:
        """Parse the cumulative ``status`` JSON column for diagnostics only.

        Returns parse coverage and the *last* cumulative counters per agent.
        The values are never used as per-interval energy.
        """
        if "status" not in self._meta.get("optional_columns_present", []):
            return {"status_column": "absent"}
        parsed = failed = 0
        last_total_wh: float | None = None
        with open(self.config.path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if not row.get("status"):
                    continue
                try:
                    node = parse_embedded_json(row["status"])
                    parsed += 1
                except SafeJsonError:
                    failed += 1
                    continue
                # cumulative counter: diagnostics only
                v = numeric_field(node, "energy_wh_total")
                if v is not None:
                    last_total_wh = v
        return {"status_column": "present", "parsed_rows": parsed,
                "parse_failures": failed,
                "last_cumulative_energy_wh_total": last_total_wh,
                "note": "energy_wh_* are cumulative diagnostics, "
                        "not per-interval energy"}
