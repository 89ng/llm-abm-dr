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
            run_config.get("run_id", "run") if isinstance(run_config, dict) else "run")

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
            run_config.get("run_id", "run") if isinstance(run_config, dict) else "run")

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
        if kind == "nonhvac_fast":
            from ..nonhvac_fast import ApplianceParameters, Traces

            path = resolve_path(spec["path"], config_dir, repo_root)
            return NonHVACFastBehaviorSource(
                Traces.read(path), expected_sha256=spec.get("appliance_sha256"),
                params=ApplianceParameters.default().with_overrides(spec.get("params", {})),
            )
        if kind == "hvac15min":
            from ..behavior.adapters.hvac15min import (
                Hvac15MinConfig,
                Hvac15MinSource,
            )
            path = resolve_path(spec["path"], config_dir, repo_root)
            hvac_config = Hvac15MinConfig(
                path=path,
                source_run_id=spec.get(
                    "source_run_id", "hvac-15min-single-day-pattern"),
                household_ids=spec.get("household_ids"),
                day_offset_s=int(spec.get("day_offset_s", 0)),
                tile_days=int(spec.get("tile_days", 1)),
                expand_to_members=bool(spec.get("expand_to_members", False)),
                day_origin_s=int(spec.get("day_origin_s", 0)),
            )
            return Hvac15MinSource(hvac_config)
        raise ValueError(f"unknown behavior source kind: {kind!r}")
    raise TypeError(f"unsupported source spec: {spec!r}")


class NonHVACFastBehaviorSource:
    """Replay household-keyed, fixed-civil-day nonhvac_fast trajectories."""

    def __init__(self, traces, *, expected_sha256: str | None = None, params=None):
        from ..nonhvac_fast import ApplianceParameters

        self.traces = traces
        self.params = params or ApplianceParameters.default()
        self.appliance_sha256 = traces.appliance_sha256
        if (self.appliance_sha256 != self.params.sha256()
                or expected_sha256 is not None and expected_sha256 != self.appliance_sha256):
            raise ValueError("nonhvac_fast appliance parameter hash mismatch")
        self._indices = {str(hid): i for i, hid in enumerate(traces.ids)}
        if len(self._indices) != len(traces.ids):
            raise ValueError("duplicate nonhvac_fast household")
        self._origin_s = 0

    def reset(self, run_config: ScenarioConfig, entity_map=None) -> None:
        import hashlib
        from datetime import datetime
        from zoneinfo import ZoneInfo

        import numpy as np

        from ..nonhvac_fast.compiler import ACTIVITIES

        if not run_config.calendar_start:
            raise ValueError("nonhvac_fast requires a calendar anchor")
        anchor = datetime.fromisoformat(run_config.calendar_start)
        if anchor.tzinfo:
            anchor = anchor.astimezone(ZoneInfo(run_config.calendar_timezone))
        self._origin_s = int((anchor.replace(tzinfo=None) -
                              datetime.fromisoformat(self.traces.start_date)).total_seconds())
        self._scenario = run_config
        self._activity_names = ACTIVITIES
        t = self.traces
        if self._origin_s < 0 or self._origin_s + run_config.horizon_s > t.occupancy.shape[1] * 900:
            raise ValueError("nonhvac_fast traces do not cover the scenario")
        self._rows = []
        digest = hashlib.sha256(self.appliance_sha256.encode())
        digest.update(str(self._origin_s).encode())
        for household in run_config.households:
            hid = household.household_id
            if hid not in self._indices:
                raise ValueError(f"missing nonhvac_fast household {hid}")
            i = self._indices[hid]
            private_wet = t.wet_w[i, :, :3].sum(axis=1, dtype=float)
            base = t.private_meter_w[i].astype(float) - private_wet
            gain = (self.params.base_sensible_fraction * base
                    + self.params.wet_sensible_fraction * private_wet)
            if (np.any(base < -1e-3) or not np.allclose(gain, t.private_gain_w[i], rtol=1e-6, atol=1e-4)
                    or np.any(t.sleeping[i] & ~t.occupancy[i])):
                raise ValueError(f"inconsistent nonhvac_fast channels for {hid}")
            digest.update(hid.encode())
            for values in (t.private_meter_w[i], gain, t.occupancy[i], t.sleeping[i], t.activities[i]):
                digest.update(values.tobytes())
            self._rows.append((household, i, gain))
        self._identity = digest.hexdigest()
        self._wet_events: dict[int, list] | None = None

    def wet_conflicts(self, elapsed_s: int) -> list:
        """Quarter-hour warning for private obligations at a peak or bedtime boundary.

        Only latent requests and programme lengths are used. Realized placements,
        future occupancy and sampled outcomes are not policy observations.
        """
        from ..contracts import SimEvent
        from ..nonhvac_fast.behavior import WET

        if self._wet_events is None:
            self._wet_events = {}
            residents = {p.household_id: p.person_id for p in self._scenario.persons}
            for job in self.traces.cycles:
                hid = self.traces.ids[int(job["household"])]
                channel = int(job["channel"])
                if hid not in residents or channel >= 3:
                    continue
                device = WET[channel]
                meta = self.traces.metadata[hid]
                if device in ("washer", "dryer") and (meta["shared_laundry"] or meta["fixed_laundry"]):
                    continue
                slot = int(job["requested_start"])
                start = slot % 96
                finish = start + int(job["duration_slots"])
                if not (start < 76 and finish > 68 or start < 92 < finish):
                    continue
                when = max(0, (slot - 1) * 900 - self._origin_s)
                if slot * 900 < self._origin_s:
                    continue
                event = SimEvent(event_id=f"wet:{hid}:{job['cycle_id']}", event_type="wet_job_conflict",
                                 person_id=residents[hid], effective_sim_s=when,
                                 payload={"device": device, "requested_start_s": slot * 900 - self._origin_s,
                                          "duration_minutes": int(job["duration_slots"]) * 15})
                self._wet_events.setdefault(when, []).append(event)
        return list(self._wet_events.get(elapsed_s, []))

    def next_boundary_s(self, elapsed_s: int) -> int:
        return elapsed_s + 900 - (self._origin_s + elapsed_s) % 900

    async def frame(self, elapsed_s: int, dt_s: int) -> BehaviorFrame:
        if elapsed_s < 0 or elapsed_s + dt_s > self.next_boundary_s(elapsed_s):
            raise ValueError("split nonhvac_fast inputs at 15-minute cell boundaries")
        t = self.traces
        slot = (self._origin_s + elapsed_s) // 900
        rows = []
        for household, i, gain in self._rows:
            present = bool(t.occupancy[i, slot])
            asleep = bool(t.sleeping[i, slot])
            indicators = dict(zip(self._activity_names, map(bool, t.activities[i, slot]), strict=True))
            activity = "away_other" if not present else "sleep" if asleep else "at_home_other"
            if present and not asleep:
                for name, code in (("cooking", "cook"), ("dishwashing", "dishwashing"),
                                   ("laundry", "laundry"), ("work", "work_home"),
                                   ("entertainment", "leisure_home")):
                    if indicators[name]:
                        activity = code
                        break
            rows.append(HouseholdBehavior(
                household_id=household.household_id, building_id=household.building_id,
                occupancy_semantics=OccupancySemantics.COUNT, household_occupied=present,
                occupants_present=int(present), occupants_sleeping=int(asleep),
                activity_code=activity, activity_indicators=indicators,
                non_hvac_electric_power_W=float(t.private_meter_w[i, slot]),
                non_hvac_sensible_gain_W=float(gain[slot]), authoritative_power="aggregate",
                mapping_provenance="nonhvac_fast:private_meter;one_present_equivalent",
            ))
        return BehaviorFrame(
            schema_version=CONTRACT_VERSION, run_id=self._scenario.run_id, tick_id=slot,
            elapsed_s=elapsed_s, dt_s=dt_s, source_kind=SourceKind.ARCHIVED_TRACE,
            source_run_id=self._identity, households=rows,
        )

    def snapshot(self) -> dict:
        return {"trajectory_sha256": self._identity, "appliance_sha256": self.appliance_sha256}

    def restore(self, state: dict) -> None:
        if state != self.snapshot():
            raise ValueError("nonhvac_fast replay inputs changed since checkpoint")
