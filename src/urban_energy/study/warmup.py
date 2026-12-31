"""Matched physical initial conditions on the original simulation calendar."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..contracts import DecisionSchedule, ScenarioConfig
from ..contracts.base import ContractModel
from ..parameters.thermal import ThermalParameterSet
from ..thermal.backend import initial_state_from_scenario
from ..thermal.state import BackendState


def digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def physical_config_sha256(
    scenario: ScenarioConfig,
    params: ThermalParameterSet,
    ventilation_sha256: str | None,
    appliance_sha256: str | None,
) -> str:
    """Exclude run IDs, intervention arms, policy, permissions and personal traits."""
    return digest(
        {
            "thermal": params.model_dump(mode="json", exclude={"run_id"}),
            "initial": initial_state_from_scenario(scenario),
            "calendar": [scenario.calendar_start, scenario.calendar_timezone],
            "decision_check_s": scenario.decision_check_s,
            "ventilation_sha256": ventilation_sha256,
            "appliance_sha256": appliance_sha256,
        }
    )


class PhysicalWarmupArtifact(ContractModel):
    """No policy, resolver, comfort, random-stream or DR-session state crosses the fork."""

    schema_version: Literal["physical_warmup.v1"] = "physical_warmup.v1"
    state: BackendState
    usual_evening_temp_C: dict[str, dict[int, float]] = Field(default_factory=dict)
    calendar_time: str
    config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    weather_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def read(cls, path: Path) -> PhysicalWarmupArtifact:
        return cls.model_validate_json(path.read_bytes())

    def fork(self, *, config_sha256: str, weather: dict, calendar_time: str) -> BackendState:
        if config_sha256 != self.config_sha256:
            raise ValueError("warmup physical configuration mismatch")
        if digest(weather) != self.weather_sha256:
            raise ValueError("warmup weather mismatch")
        if calendar_time != self.calendar_time or digest(self.state.model_dump()) != self.state_sha256:
            raise ValueError("warmup calendar or state mismatch")
        return self.state.model_copy(deep=True)


class _HoldTargets:
    """Keep the declared controls in effect, including dynamic WCC feedback."""

    def reset(self, profiles, seed_spec):
        pass

    def advance(self, observations):
        return DecisionSchedule()

    def ingest_feedback(self, feedback):
        pass

    def snapshot(self):
        return {}


async def run_physical_warmup(
    *,
    scenario: ScenarioConfig,
    wiring: dict[str, Any],
    run_dir: Path,
    config_dir: Path,
    repo_root: Path,
    warmup_s: int = 14 * 86400,
    behavior_source=None,
    survey_feedback: bool = False,
) -> PhysicalWarmupArtifact:
    """Run a DR-free prefix with fixed targets or deterministic survey feedback.

    Fork with run_closed_loop(physical_warmup=artifact, ...) on the same clock.
    Keep the full source horizon so horizon-dependent draws are identical.
    """
    from ..simulation.runner import run_closed_loop

    if not 0 < warmup_s <= scenario.horizon_s:
        raise ValueError("warmup must be a positive prefix of the scenario")
    neutral: dict[str, Any] = dict(wiring, policy="hold_targets", dr_events=[], events=[], intervention=None)
    if survey_feedback:
        spec = wiring.get("policy")
        if not isinstance(spec, dict) or spec.get("kind") != "survey_feedback_v0":
            raise ValueError("Survey warmup requires survey_feedback_v0 profiles")
        neutral["policy"] = spec
    source_spec = neutral.get("source")
    if behavior_source is None and isinstance(source_spec, dict) and source_spec.get("kind") == "as1":
        raise ValueError("physical warmup requires an offline behavior source")
    # Freeze occupied hourly means on the same local axis as the matched
    # metrics. No treatment-day observation contributes to this reference.
    totals: dict[str, dict[int, list[float]]] = {}

    def accumulate(segments):
        for seg in segments:
            if seg.household_occupied is False or seg.local_start_s is None:
                continue
            start = seg.local_start_s
            left, end = max(17 * 3600, start), min(23 * 3600, start + seg.dt_s)
            while left < end:
                hour = int(left // 3600)
                right = min(end, (hour + 1) * 3600)
                fraction = ((left + right) * .5 - start) / seg.dt_s
                temp = seg.t_start_C + (seg.t_end_C - seg.t_start_C) * fraction
                sums = totals.setdefault(seg.household_id, {}).setdefault(hour, [0.0, 0.0])
                sums[0] += temp * (right - left)
                sums[1] += right - left
                left = right

    status = await run_closed_loop(
        scenario=scenario,
        wiring=neutral,
        run_dir=run_dir,
        config_dir=config_dir,
        repo_root=repo_root,
        policy=None if survey_feedback else _HoldTargets(),
        behavior_source=behavior_source,
        stop_at_s=warmup_s,
        trace_names=set(),
        segment_observer=accumulate,
        checkpoint_interval_ticks=warmup_s,
    )
    if status["status"] != "completed" or status["energy_balance_violations"]:
        raise RuntimeError("physical warmup failed")
    checkpoint = json.loads((run_dir / "checkpoint.json").read_text())
    state = BackendState.model_validate(checkpoint["thermal_backend"]["state"])
    artifact = PhysicalWarmupArtifact(
        state=state,
        usual_evening_temp_C={hid: {hour: total / duration for hour, (total, duration) in hours.items()}
                              for hid, hours in totals.items()},
        calendar_time=checkpoint["calendar_time"],
        config_sha256=checkpoint["physical_config_sha256"],
        weather_sha256=digest(checkpoint["weather"]),
        state_sha256=digest(state.model_dump()),
    )
    tmp = run_dir / "physical_warmup.json.tmp"
    tmp.write_text(artifact.model_dump_json(indent=2) + "\n")
    tmp.replace(run_dir / "physical_warmup.json")
    return artifact
