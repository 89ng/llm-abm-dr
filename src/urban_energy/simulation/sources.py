"""BehaviorSource wiring for the M5 runner.

- ``ConstantBehaviorSource``: synthetic per-household constant occupancy /
  activity / non-HVAC load, driven purely by scenario + run config.
- ``make_behavior_source``: factory dispatching on the run wiring config
  (``source`` key) to either the synthetic source or M3's
  ``ArchivedTraceSource`` (or the 15-min adapter in future).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    HouseholdBehavior,
    OccupancySemantics,
    ScenarioConfig,
    SourceKind,
)


class ConstantBehaviorSource:
    """Deterministic synthetic source: same rows every tick (declared)."""

    def __init__(
        self,
        households: list[HouseholdBehavior],
        source_run_id: str = "synthetic-constant",
    ) -> None:
        self._households = households
        self._source_run_id = source_run_id
        self._run_id = "uninitialized"

    @classmethod
    def from_scenario(
        cls, scenario: ScenarioConfig, spec: dict[str, Any] | None = None
    ) -> "ConstantBehaviorSource":
        spec = spec or {}
        power = spec.get("non_hvac_electric_power_W", 200.0)
        activity = spec.get("activity_code", "leisure_home")
        occupancy_semantics = spec.get("occupancy_semantics", "count")
        persons_by_hh: dict[str, list[str]] = {}
        for p in scenario.persons:
            persons_by_hh.setdefault(p.household_id, []).append(p.person_id)
        rows = []
        for h in scenario.households:
            members = persons_by_hh.get(h.household_id, [])
            if occupancy_semantics == "count":
                present = spec.get("occupants_present", max(1, len(members)))
                sleeping = spec.get("occupants_sleeping", 0)
                rows.append(HouseholdBehavior(
                    household_id=h.household_id, building_id=h.building_id,
                    occupants_present=present, occupants_sleeping=sleeping,
                    occupancy_semantics=OccupancySemantics.COUNT,
                    non_hvac_electric_power_W=power,
                    authoritative_power="aggregate",
                    activity_code=activity,
                    person_activity={pid: activity for pid in members},
                    quality_flags=["synthetic_constant"],
                    mapping_provenance="constant synthetic source (M5 wiring)",
                ))
            else:
                rows.append(HouseholdBehavior(
                    household_id=h.household_id, building_id=h.building_id,
                    household_occupied=spec.get("household_occupied", True),
                    household_sleeping=spec.get("household_sleeping", False),
                    occupancy_semantics=OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN,
                    non_hvac_electric_power_W=power,
                    authoritative_power="aggregate",
                    activity_code=activity,
                    quality_flags=["synthetic_constant"],
                    mapping_provenance="constant synthetic source (M5 wiring)",
                ))
        return cls(rows, source_run_id=spec.get("source_run_id", "synthetic-constant"))

    def reset(self, run_config: Any, entity_map: Any = None) -> None:
        self._run_id = getattr(run_config, "run_id", None) or (
            run_config.get("run_id") if isinstance(run_config, dict) else "run")

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        # dt_s = elapsed_s // dt_s would drift; frame is emitted for the
        # caller's [elapsed_s, elapsed_s + dt_s) window.
        tick = 0 if dt_s <= 0 else elapsed_s // dt_s
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self._run_id,
            tick_id=int(tick), elapsed_s=elapsed_s, dt_s=dt_s,
            source_kind=SourceKind.SYNTHETIC_FIXTURE,
            source_run_id=self._source_run_id,
            households=self._households,
        )

    def snapshot(self) -> dict:
        return {"run_id": self._run_id, "source": "constant"}

    def restore(self, state: dict) -> None:
        self._run_id = state.get("run_id", self._run_id)


class As1ActivitySource:
    """BehaviorSource driven by the AS1 policy's live agent plans (R2-01).

    The coordinator binds the policy after construction; each frame asks the
    policy for the agents' current activity state (read at interval start —
    the frozen input for ``[t, t+dt)``). Fixed-activity replay sources stay
    the declared control mode; this kind is only valid with an AS1-family
    policy.
    """

    source_id = "as1_activity"

    def __init__(self, spec: dict[str, Any] | None = None) -> None:
        self._spec = spec or {}
        self._policy: Any | None = None
        self._run_id = "uninitialized"

    def bind(self, policy: Any) -> None:
        if not hasattr(policy, "as1_frame"):
            raise TypeError(
                "source kind 'as1' requires a policy exposing "
                "as1_frame(elapsed_s, dt_s) (AS1-family only)")
        self._policy = policy

    def reset(self, run_config: Any, entity_map: Any = None) -> None:
        self._run_id = getattr(run_config, "run_id", None) or (
            run_config.get("run_id") if isinstance(run_config, dict) else "run")

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        if self._policy is None:
            raise RuntimeError(
                "As1ActivitySource.frame before policy bind")
        return await self._policy.as1_frame(elapsed_s, dt_s)

    def snapshot(self) -> dict:
        return {"run_id": self._run_id, "source": "as1_activity"}

    def restore(self, state: dict) -> None:
        self._run_id = state.get("run_id", self._run_id)


def make_behavior_source(
    spec: Any,
    scenario: ScenarioConfig,
    config_dir,
    repo_root,
) -> Any:
    """Dispatch on the wiring ``source`` spec.

    ``spec`` may be the string "synthetic_constant" or a mapping like::

        source:
          kind: archived_trace
          path: "@root/data/local/raw/traces/rand48.csv"
          agent_to_household: {"1": "h001"}
          final_hold_s: 600
    """
    from ..config import resolve_path

    if spec is None or spec == "synthetic_constant":
        return ConstantBehaviorSource.from_scenario(scenario)
    if isinstance(spec, dict):
        kind = spec.get("kind", "synthetic_constant")
        if kind == "synthetic_constant":
            return ConstantBehaviorSource.from_scenario(scenario, spec)
        if kind == "as1":
            return As1ActivitySource(spec)
        if kind == "archived_trace":
            from ..behavior.adapters.trace import (
                ArchivedTraceSource,
                TraceAdapterConfig,
            )
            path = resolve_path(spec["path"], config_dir, repo_root)
            cfg = TraceAdapterConfig(
                path=str(path),
                source_run_id=spec.get("source_run_id", Path(str(path)).stem),
                source_origin_s=int(spec.get("source_origin_s", 28801)),
                final_hold_s=int(spec.get("final_hold_s", 600)),
                agent_to_household=spec.get("agent_to_household"),
                agent_to_building=spec.get("agent_to_building"),
            )
            return ArchivedTraceSource(cfg)
        if kind == "hvac15min":
            from ..behavior.adapters.hvac15min import (
                Hvac15MinConfig,
                Hvac15MinSource,
            )
            path = resolve_path(spec["path"], config_dir, repo_root)
            cfg = Hvac15MinConfig(
                path=path,
                source_run_id=spec.get(
                    "source_run_id", "hvac-15min-single-day-pattern"),
                household_ids=spec.get("household_ids"),
                day_offset_s=int(spec.get("day_offset_s", 0)),
                tile_days=int(spec.get("tile_days", 1)),
                expand_to_members=bool(spec.get("expand_to_members", False)),
                day_origin_s=int(spec.get("day_origin_s", 0)),
            )
            return Hvac15MinSource(cfg)
        raise ValueError(f"unknown behavior source kind: {kind!r}")
    raise TypeError(f"unsupported source spec: {spec!r}")
