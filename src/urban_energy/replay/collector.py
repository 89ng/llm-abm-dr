"""FrameCollector: commit-per-tick assembly over the transport JSONL.

A tick is *committed* only when a ``frame_end`` watermark line for that tick
declared ``complete=true`` and all ``expected_household_ids`` have arrived in
``behavior_frame`` lines.  Rules (D09):

- duplicate deliveries (same ``event_id``) are idempotent -- reported as
  ``duplicate`` and never double-applied;
- out-of-order delivery *within* uncommitted ticks is fine: the collector
  buffers and commits when the watermark condition holds;
- any write to a tick ``<=`` the last committed tick is rejected
  (``rejected_committed``): history cannot be rewritten;
- a tick missing inputs simply never commits -- the run stalls/fails rather
  than silently treating absent households as empty.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from ..contracts import BehaviorFrame, TransportLine
from ..contracts.enums import TransportMessageType


class IngestStatus(str, Enum):
    COMMITTED = "committed"
    BUFFERED = "buffered"
    DUPLICATE = "duplicate"
    REJECTED_COMMITTED = "rejected_committed"
    ERROR = "error"


@dataclass
class _TickBuffer:
    frames: dict[str, "HouseholdKey"] = field(default_factory=dict)
    arrived: set = field(default_factory=set)
    expected: set = field(default_factory=set)
    frame_end_seen: bool = False
    complete: bool = False
    payload_frames: list[dict] = field(default_factory=list)
    run_id: str | None = None
    elapsed_s: int | None = None
    dt_s: int | None = None


@dataclass
class Commit:
    tick_id: int
    elapsed_s: int
    dt_s: int
    frame: BehaviorFrame


class FrameCollector:
    def __init__(self, run_id: str | None = None) -> None:
        self.run_id = run_id
        self.committed_tick = -1
        self.commits: list[Commit] = []
        self._pending: dict[int, _TickBuffer] = {}
        self._seen: set[str] = set()
        self.rejected: list[dict] = []
        self.duplicates = 0
        # commits older than the tail kept in self.commits (post-restore)
        self._restored_commit_count = 0

    @property
    def n_commits_total(self) -> int:
        """Total committed ticks including pre-restore history."""
        return self._restored_commit_count + len(self.commits)

    def ingest(self, line: TransportLine) -> IngestStatus:
        if line.event_id in self._seen:
            self.duplicates += 1
            return IngestStatus.DUPLICATE
        self._seen.add(line.event_id)
        tick = line.tick_id
        if tick is not None and tick <= self.committed_tick:
            self.rejected.append({
                "event_id": line.event_id, "tick_id": tick,
                "reason": "write to already-committed tick"})
            return IngestStatus.REJECTED_COMMITTED
        if line.message_type == TransportMessageType.BEHAVIOR_FRAME:
            if tick is None:
                self.rejected.append({"event_id": line.event_id,
                                      "reason": "frame without tick_id"})
                return IngestStatus.ERROR
            try:
                frame = line.behavior_frame()
            except ValueError as exc:
                self.rejected.append({"event_id": line.event_id,
                                      "reason": f"bad payload: {exc}"})
                return IngestStatus.ERROR
            buf = self._pending.setdefault(tick, _TickBuffer())
            buf.payload_frames.append(frame)
            for hh in frame.households:
                buf.arrived.add(hh.household_id)
            buf.run_id = frame.run_id
            buf.elapsed_s = frame.elapsed_s
            buf.dt_s = frame.dt_s
            return self._try_commit(tick, buf)
        if line.message_type == TransportMessageType.FRAME_END:
            if tick is None:
                self.rejected.append({"event_id": line.event_id,
                                      "reason": "frame_end without tick_id"})
                return IngestStatus.ERROR
            buf = self._pending.setdefault(tick, _TickBuffer())
            buf.frame_end_seen = True
            buf.complete = bool(line.complete)
            buf.expected = set(line.expected_household_ids or [])
            return self._try_commit(tick, buf)
        self.rejected.append({"event_id": line.event_id,
                              "reason": "unknown message_type"})
        return IngestStatus.ERROR

    def _try_commit(self, tick: int, buf: _TickBuffer) -> IngestStatus:
        if not (buf.frame_end_seen and buf.complete):
            return IngestStatus.BUFFERED
        if not buf.expected.issubset(buf.arrived):
            return IngestStatus.BUFFERED
        # merge households across possibly partitioned frame lines; stable
        # order = order of first arrival
        merged: dict[str, object] = {}
        for f in buf.payload_frames:
            for hh in f.households:
                merged.setdefault(hh.household_id, hh)
        if buf.expected and set(merged) != buf.expected:
            return IngestStatus.BUFFERED
        if not buf.payload_frames:
            # watermark with no frame content: cannot commit, stall instead
            # of fabricating an empty frame
            return IngestStatus.BUFFERED
        base = buf.payload_frames[0]
        frame = base.model_copy(update={"households": list(merged.values())})
        self.commits.append(Commit(tick_id=tick, elapsed_s=frame.elapsed_s,
                                   dt_s=frame.dt_s, frame=frame))
        self.committed_tick = tick
        # a commit also seals all earlier ticks: nothing before may be
        # written any more
        for t in [t for t in self._pending if t <= tick]:
            del self._pending[t]
        return IngestStatus.COMMITTED

    def snapshot(self) -> dict:
        last = self.commits[-1] if self.commits else None
        return {"committed_tick": self.committed_tick,
                "n_commits": len(self.commits),
                "pending_ticks": sorted(self._pending),
                "duplicates": self.duplicates,
                "rejected": list(self.rejected),
                "last_commit": (
                    {"tick_id": last.tick_id, "elapsed_s": last.elapsed_s,
                     "dt_s": last.dt_s,
                     "frame": last.frame.model_dump(mode="json")}
                    if last is not None else None)}

    def restore(self, state: dict) -> None:
        """Restore audit/ordering state. Uncommitted buffers are NOT
        restored: lines for ticks > committed_tick must be re-delivered
        after resume, and _seen stays empty so they are not mistaken for
        duplicates (committed ticks are rejected via the tick check, not
        the dedup set)."""
        self.committed_tick = int(state.get("committed_tick", -1))
        self.duplicates = int(state.get("duplicates", 0))
        self.rejected = list(state.get("rejected") or [])
        self._seen = set()
        self._pending = {}
        last = state.get("last_commit")
        n = int(state.get("n_commits", 0))
        if last is not None:
            frame = BehaviorFrame.model_validate(last["frame"])
            # keep only the tail commit so commits[-1] stays valid; the
            # earlier (n-1) commits are counted via _restored_commit_count
            self.commits = [Commit(
                tick_id=int(last["tick_id"]),
                elapsed_s=int(last["elapsed_s"]),
                dt_s=int(last["dt_s"]), frame=frame)]
            self._restored_commit_count = max(0, n - 1)
        else:
            self.commits = []
            self._restored_commit_count = n
