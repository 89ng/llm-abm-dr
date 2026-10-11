"""M3 replay: transport modes, frame collector and run wiring.

Three transports share one JSONL contract (``contracts.TransportLine``) plus
the ``frame_end`` watermark:

- ``fast``   virtual clock (default, CI): no wall-clock sleep; frames are
             published in simulation order as soon as inputs are complete.
- ``paced``  ``sim_seconds_per_wall_second`` delivery through a bounded queue
             with backpressure.
- ``fault``  reproducible delay/reorder/duplicate/drop/429/breakpoint
             injection; writes to already-committed ticks are rejected.

Same input + same actions + same seed must give identical physical results on
all three transports; only wall-clock differs.
"""
from .collector import FrameCollector, IngestStatus
from .transport import (
    FaultSpec,
    apply_faults,
    deliver_events,
    make_frame_lines,
)
from .replayer import Replayer, ReplayConfig, ReplayResult
from .fixture_backend import FixtureResolver, FixtureThermalBackend
from .scripted_policy import ScriptedFeedbackPolicy
from .runner import run_fixture_loop, composed_run

__all__ = [
    "FrameCollector",
    "IngestStatus",
    "FaultSpec",
    "apply_faults",
    "deliver_events",
    "make_frame_lines",
    "Replayer",
    "ReplayConfig",
    "ReplayResult",
    "FixtureResolver",
    "FixtureThermalBackend",
    "ScriptedFeedbackPolicy",
    "run_fixture_loop",
    "composed_run",
]
