"""M5 stage-1 closed-loop runner: real components over the contract order.

Order per tick (contract v0.1):

1. materialize behavior frame (frozen snapshot input);
2. materialize observations (physics + comfort + permissions + DR/events);
3. cheap ``policy.advance`` -> DecisionSchedule;
4. ``policy.decide`` for due persons;
5. deterministic resolve (ActionResolverSkeleton);
6. physics step over the committed interval (M2 ThermalBackend);
7. comfort accumulation over *completed* segments only (M2 evaluator);
8. feedback -> policy.ingest_feedback; atomic checkpoint.

Components are wired so that the resolver and backend are the same ones the
LLM path will use: swapping the ResidentPolicy does not change physics,
resolution, or the contract cadence.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..behavior.adapters.activity_map import PRESENCE as _ACTIVITY_PRESENCE
from ..contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    AppliedControl,
    ComfortReference,
    ComfortState,
    DecisionBatch,
    FeedbackBatch,
    FeedbackPerson,
    ObservationBatch,
    PersonObservation,
    ScenarioConfig,
    SimEvent,
    StepResult,
)
from ..comfort.evaluator import ComfortEvaluator, ComfortSegment, PersonComfortProfile
from ..parameters.thermal import params_from_scenario
from ..study.warmup import PhysicalWarmupArtifact, physical_config_sha256
from ..thermal.backend import ThermalBackend, initial_state_from_scenario
from ..thermal.ventilation import ExtraVentilationSchedule
from .action_resolver import ActionResolverSkeleton, batch_matches_snapshot
from .dr_session import DRSessionManager
from ..contracts.protocols import BehaviorSource
from .sources import make_behavior_source


def _write_checkpoint(run_dir: Path, ckpt: dict) -> Path:
    """tmp file + atomic rename so a checkpoint is either complete or absent."""
    tmp = run_dir / "checkpoint.json.tmp"
    final = run_dir / "checkpoint.json"
    tmp.write_text(json.dumps(ckpt, indent=2, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, final)
    return final


log = logging.getLogger("urban_energy.simulation.runner")


def _person_segment_presence(hb, person_id: str) -> bool | None:
    """Presence of one person over a segment, or None for unknown.

    Unknown means "let the evaluator's unknown-presence policy decide";
    we only claim True/False on evidence: explicit per-person activity
    (canonical code -> declared prior) or a household-level occupancy
    signal. A count of N>0 with no per-person map marks every resident
    present (declared upper-bound approximation, review B #4).
    """
    act = (hb.person_activity or {}).get(person_id)
    if act is not None:
        prior = _ACTIVITY_PRESENCE.get(act, "unknown")
        if prior == "away":
            return False
        if prior == "home":
            return True
        # unknown-coded activity: fall through to household signal
    if hb.household_occupied is not None:
        return bool(hb.household_occupied)
    if hb.occupants_present is not None:
        return hb.occupants_present > 0
    return None


# ------------------------------------------------------------------ policies


def make_policy(spec: Any, scenario: ScenarioConfig,
                config_dir=None, repo_root=None,
                live_ctx: dict | None = None) -> Any:
    """Build a ResidentPolicy from the wiring ``policy`` spec.

    ``live_ctx`` carries the coordinator-built live-smoke resources
    (``LiveBudget``, metrics sink, profile) into endpoint-mode policies;
    offline construction never receives one.
    """
    if spec is None or spec == "survey_feedback_v0" or (
        isinstance(spec, dict) and spec.get("kind") == "survey_feedback_v0"
    ):
        from ..behavior.survey_feedback.policy import SurveyFeedbackPolicy

        params = spec.get("params") if isinstance(spec, dict) else None
        return SurveyFeedbackPolicy(params)
    kind = spec.get("kind") if isinstance(spec, dict) else spec
    if (isinstance(spec, dict) and (spec.get("llm") or {}).get("mode") == "endpoint"
            and not live_ctx):
        raise ValueError("policy.llm.mode='endpoint' is only reachable via --mode live-smoke")
    if kind == "scripted_feedback":
        from ..replay.scripted_policy import ScriptedFeedbackPolicy

        params = (spec or {}).get("params") if isinstance(spec, dict) else None
        return ScriptedFeedbackPolicy(params)
    if kind == "decision_only":
        from .resident_runtime import make_decision_policy
        return make_decision_policy(spec if isinstance(spec, dict) else {}, scenario,
                                    config_dir, repo_root, live_ctx)
    if kind == "decision_replay":
        from ..config import resolve_path
        from ..replay.decision_policy import DecisionReplayPolicy
        if live_ctx or not isinstance(spec, dict) or spec.get("llm") or not spec.get("path"):
            raise ValueError("Decision replay is offline only and requires a path")
        return DecisionReplayPolicy(resolve_path(spec["path"], config_dir, repo_root),
                                    frozen_counterfactual=bool(spec.get("frozen_counterfactual")))
    if kind == "llm":
        return _make_llm_policy(spec, scenario, config_dir, repo_root, live_ctx)
    if kind == "as1":
        return _make_as1_policy(spec, scenario, config_dir, repo_root,
                                live_ctx=live_ctx)
    raise ValueError(
        f"unknown resident policy {kind!r}; "
        "supported: survey_feedback_v0, scripted_feedback, llm, as1, decision_only, decision_replay"
    )


def _make_llm_policy(spec: dict, scenario: ScenarioConfig,
                     config_dir, repo_root, live_ctx=None) -> Any:
    """LLM resident policy: M1 LLMResidentPolicy + persona wiring (D10/D15).

    ``closed_loop.policy.llm.mode``:

    - ``mock`` (default): in-process scripted endpoint — real client/policy
      path, no sockets, no paid calls. ``mock_action`` fixes the tool-call
      payload for every decision.
    - ``endpoint``: authorized live execution with a durable budget.
    """
    import httpx

    from ..behavior.llm.client import LLMClient, LLMClientConfig, RetryPolicy
    from ..behavior.llm.persona import PersonaConfig
    from ..behavior.llm.policy import ComfortPolicyConfig, LLMResidentPolicy
    from ..config import resolve_path

    llm_cfg = dict(spec.get("llm") or {})
    persona_raw = spec.get("persona")
    pcfg = None
    if persona_raw:
        pcfg = PersonaConfig(
            path=(str(resolve_path(persona_raw["path"], config_dir, repo_root))
                  if persona_raw.get("path") else None),
            texts=persona_raw.get("texts"),
            id_field=persona_raw.get("id_field", "id"),
            text_field=persona_raw.get("text_field", "background_story"),
            name_field=persona_raw.get("name_field", "name"),
            variant=persona_raw.get("variant", "original"),
            on_missing=persona_raw.get("on_missing", "error"),
            id_namespace=persona_raw.get("id_namespace"),
        )

    # fail before spawning resources: an unreadable persona source must
    # error before the httpx client exists (init-failure ownership, R3-07)
    if pcfg is not None and pcfg.path and not Path(pcfg.path).exists():
        raise FileNotFoundError(
            f"policy.persona.path does not exist: {pcfg.path}")

    mode = llm_cfg.get("mode", "mock")
    endpoint = None
    if mode == "mock":
        from .llm_mock import ScriptedEndpoint
        endpoint = ScriptedEndpoint(
            action=llm_cfg.get("mock_action"),
            model=llm_cfg.get("model", "mock-model"))
        http_client = httpx.AsyncClient(transport=endpoint.transport())
        client = LLMClient(LLMClientConfig(
            model=endpoint.model, base_url="http://mock.local/v1",
            api_key_env=None, offline=True,
            retry=RetryPolicy(max_attempts=int(llm_cfg.get("max_attempts", 1))),
        ), http_client=http_client)
    elif mode == "endpoint":
        from ..behavior.llm.provider import ProviderFactory
        client = ProviderFactory.create(llm_cfg, live_ctx)
    else:
        raise ValueError(f"unknown policy.llm.mode {mode!r}")

    policy: Any = LLMResidentPolicy(
        client,
        ComfortPolicyConfig(
            persona=pcfg,
            temperature=float(llm_cfg.get("temperature", 0.0 if mode == "endpoint" else 0.7)),
            max_tokens=llm_cfg.get("max_tokens", 256),
            enable_equipment_actions=bool(
                llm_cfg.get("enable_equipment_actions", False)),
        ),
        run_id=scenario.run_id,
    )
    # exposed for offline verification (captured request bodies)
    policy.mock_endpoint = endpoint
    policy.mock_http_client = http_client if endpoint is not None else None
    return policy


def _make_as1_policy(spec: dict, scenario: ScenarioConfig,
                     config_dir, repo_root,
                     live_ctx: dict | None = None) -> Any:
    """AS1 resident policy: real AgentSociety EnergyAgents (M1 integration).

    ``closed_loop.policy.as1``:

    - ``persona``: same shape as the LLM policy's persona block (``path``
      resolved against config_dir/repo_root, or ``texts``); strict
      ``on_missing='error'`` default.
    - ``llm``: ``mode: scripted`` (default, offline) drives the vendored
      ``atext_request`` surface with a deterministic handler;
      ``mock_action`` sets the comfort-decision JSON payload.
    - ``agent_params``: vendored ``SocietyAgentConfig`` overrides.
    """
    from ..behavior.llm.as1_runtime import (
        AS1PolicyConfig,
        AS1ResidentPolicy,
        ScriptedAS1LLM,
    )
    from ..behavior.llm.persona import PersonaConfig
    from ..behavior.llm.policy import ComfortPolicyConfig
    from ..config import resolve_path

    spec = spec or {}
    persona_raw = spec.get("persona")
    pcfg = None
    if persona_raw:
        pcfg = PersonaConfig(
            path=(str(resolve_path(persona_raw["path"], config_dir, repo_root))
                  if persona_raw.get("path") else None),
            texts=persona_raw.get("texts"),
            id_field=persona_raw.get("id_field", "id"),
            text_field=persona_raw.get("text_field", "background_story"),
            name_field=persona_raw.get("name_field", "name"),
            variant=persona_raw.get("variant", "original"),
            on_missing=persona_raw.get("on_missing", "error"),
            id_namespace=persona_raw.get("id_namespace"),
        )
    llm_cfg = dict(spec.get("llm") or {})
    mode = llm_cfg.get("mode", "scripted")
    if mode == "endpoint":
        if live_ctx is None:
            raise ValueError(
                "policy.llm.mode='endpoint' is only reachable via "
                "--mode live-smoke (real provider calls are never made "
                "from the offline path)")
        scripted = _make_live_as1_llm(llm_cfg, live_ctx, scenario.run_id)
    elif mode != "scripted":
        raise ValueError(
            f"policy.llm.mode {mode!r} unsupported for as1; supported: "
            "scripted (offline double) and endpoint (--mode live-smoke)")
    else:
        scripted = ScriptedAS1LLM(
            comfort_decision=llm_cfg.get("mock_action"),
            guidance_option=llm_cfg.get("guidance_option", "Stay at home"),
            plan=llm_cfg.get("plan"),
        )
    comfort_raw = dict(spec.get("comfort") or {})
    max_attempts = int(comfort_raw.get("max_attempts", 3))
    if max_attempts < 1:
        raise ValueError(
            "policy.comfort.max_attempts must be >= 1 — it bounds how many "
            "times a one-shot comfort offer may be retried before the "
            "coordinator sees an exhaustion failure")
    comfort = ComfortPolicyConfig(
        discomfort_trigger_s=int(
            comfort_raw.get("discomfort_trigger_s", 1800)),
        decision_cooldown_s=int(comfort_raw.get("decision_cooldown_s", 900)),
        decision_validity_s=int(
            comfort_raw.get("decision_validity_s", 1800)),
        retry_backoff_s=int(comfort_raw.get("retry_backoff_s", 60)),
        max_attempts=max_attempts,
        enable_equipment_actions=bool(
            comfort_raw.get("enable_equipment_actions", False)),
    )
    policy: Any = AS1ResidentPolicy(
        AS1PolicyConfig(
            persona=pcfg,
            comfort=comfort,
            agent_params=dict(spec.get("agent_params") or {}),
            # declared load model for source.kind: as1 frames (R2-01)
            activity_power_W=dict(spec.get("activity_power_W") or {}),
            base_load_W=float(spec.get("base_load_W", 60.0)),
            default_activity_power_W=float(
                spec.get("default_activity_power_W", 100.0)),
        ),
        llm=scripted,
        run_id=scenario.run_id,
    )
    # exposed for offline verification (recorded outbound dialogs)
    policy.scripted_llm = scripted
    return policy


def _make_live_as1_llm(llm_cfg: dict, live_ctx: dict, run_id: str) -> Any:
    """Real provider stack for ``policy.llm.mode: endpoint`` (live-smoke).

    Single LLMClient, in-flight = 1, no SDK retries; the shared
    ``LiveBudget`` gates every provider attempt and reconciles usage via
    the metrics sink. ``api_call_profile`` selects whether the declared
    smoke overrides are injected — ``original`` never applies them.
    """
    from ..behavior.llm.as1_live import RealAS1LLM
    from ..behavior.llm.provider import ProviderFactory

    client = ProviderFactory.create(llm_cfg, live_ctx, as1=True)
    profile = live_ctx["api_call_profile"]
    adapter = RealAS1LLM(
        client,
        api_call_profile=profile,
        smoke_overrides=live_ctx.get("smoke_overrides"),
        run_id=run_id,
    )
    # the runner created the client's transport — hand it to the adapter
    # so policy teardown closes it via the standard close() path
    adapter._owned_client = client
    return adapter


def policy_profiles(wiring: dict, scenario: ScenarioConfig) -> list[dict]:
    """Profile records for policy.reset().

    Explicit ``profiles:`` win — either at ``closed_loop.profiles`` or
    nested under ``closed_loop.policy.profiles`` (both are honored; the
    top-level form takes precedence). Otherwise derive
    ``resident_traits`` records from scenario persons (T_pref and comfort
    bands taken from the scenario; missing values left for params defaults).
    """
    if wiring.get("profiles"):
        return list(wiring["profiles"])
    pol = wiring.get("policy")
    if isinstance(pol, dict) and pol.get("profiles"):
        return list(pol["profiles"])
    profs: list[dict] = []
    for p in scenario.persons:
        hh = next(h for h in scenario.households
                  if h.household_id == p.household_id)
        low = p.comfort_low_C if p.comfort_low_C is not None else 19.0
        high = p.comfort_high_C if p.comfort_high_C is not None else 24.0
        profs.append({
            "kind": "resident_traits",
            "person_id": p.person_id,
            "household_id": p.household_id,
            "building_id": hh.building_id,
            "T_pref_C": p.T_pref_C if p.T_pref_C is not None else (low + high) / 2.0,
            "comfort_low_C": low,
            "comfort_high_C": high,
            "comfort_source": "scenario_person",
            "trait_source": {"comfort": "scenario.person"},
        })
    return profs


# ------------------------------------------------------------------ run spec


def _due_events(wiring: dict, elapsed_s: int, dt_s: int) -> list[SimEvent]:
    return [
        SimEvent.model_validate(e) for e in wiring.get("events", [])
        if elapsed_s <= int(e.get("effective_sim_s", -1)) < elapsed_s + dt_s
    ]


# ------------------------------------------------------------------ runner


def build_live_ctx(wiring: dict, run_dir: Path, config_dir,
                   repo_root, run_id: str) -> dict:
    """Construct the shared live-smoke resources for one run/stage.

    ``LiveBudget`` loads the round's shared ledger (``budget.state_path``
    — all stage configs point at the same file); the metrics fanout
    writes this run's per-call attribution log into its own run dir.
    """
    from ..behavior.llm.provider import _validate_smoke_overrides
    from ..behavior.llm.live_budget import LiveBudget, LiveBudgetConfig
    from ..telemetry.llm.metrics import FanoutSink, JsonlMetricsSink
    from ..config import resolve_path

    live_spec = dict(wiring.get("live_smoke") or {})
    if not live_spec:
        raise ValueError(
            "--mode live-smoke requires a closed_loop.live_smoke block "
            "(api_call_profile + shared budget) — real provider calls "
            "are never made implicitly")
    bcfg = dict(live_spec.get("budget") or {})
    state_path = bcfg.pop("state_path", None)
    if not state_path:
        state_path = str((run_dir / "budget.json").resolve())
    if state_path:
        state_path = str(resolve_path(
            str(state_path), config_dir, repo_root))

    def _opt_int(key: str, default: int | None) -> int | None:
        v = bcfg.get(key, default)
        return None if v is None else int(v)

    def _opt_float(key: str, default: float | None) -> float | None:
        v = bcfg.get(key, default)
        return None if v is None else float(v)

    budget = LiveBudget(LiveBudgetConfig(
        # null in config = unlimited (formal experiments); the smoke
        # envelope stays 200 attempts / 1800 s unless explicitly relaxed
        max_attempts=_opt_int("max_attempts", 200),
        max_input_tokens=int(bcfg.get("max_input_tokens", 1_000_000)),
        max_output_tokens=int(bcfg.get("max_output_tokens", 100_000)),
        wall_seconds=_opt_float("wall_seconds", 1800.0),
        # smoke round: token totals are agreed monitoring thresholds;
        # formal experiments set enforce_tokens: true (or omit => strict)
        enforce_tokens=bool(bcfg.get("enforce_tokens", True)),
        # declared per-request output ceiling when the caller omits
        # max_tokens (covers reasoning tokens the service bills as
        # output); ``reserved_output_tokens`` kept as a deprecated alias
        default_output_ceiling=int(
            bcfg.get("default_output_ceiling")
            or bcfg.get("reserved_output_tokens")
            or 2048),
        prior_attempts=int(bcfg.get("prior_attempts", 0)),
        prior_input_tokens=int(bcfg.get("prior_input_tokens", 0)),
        prior_output_tokens=int(bcfg.get("prior_output_tokens", 0)),
        ref_input_chf_per_mtok=float(
            bcfg.get("ref_input_chf_per_mtok", 0.0322)),
        ref_cached_input_chf_per_mtok=float(
            bcfg.get("ref_cached_input_chf_per_mtok", 0.0032)),
        ref_output_chf_per_mtok=float(
            bcfg.get("ref_output_chf_per_mtok", 0.0965)),
        state_path=state_path,
    ), exclusive=True)
    budget.set_stage(str(live_spec.get("stage") or run_id))
    metrics = FanoutSink(
        budget, JsonlMetricsSink(run_dir / "llm_calls.jsonl"))
    live_ctx = {
        "authorized": True,
        "budget": budget,
        "metrics": metrics,
        "api_call_profile": str(
            live_spec.get("api_call_profile") or "original"),
        # validated at ctx build so unapproved paths fail before wiring
        "smoke_overrides": _validate_smoke_overrides(
            dict(live_spec.get("smoke_overrides") or {})),
        "debug_payload_dir": (
            str(resolve_path(str(live_spec["debug_payload_dir"]),
                             config_dir, repo_root))
            if live_spec.get("debug_payload_dir") else None),
    }
    if live_ctx["api_call_profile"] not in ("original", "llm-abm-smoke"):
        raise ValueError(
            "live_smoke.api_call_profile must be 'original' or "
            f"'llm-abm-smoke', got {live_ctx['api_call_profile']!r}")
    return live_ctx


def _live_request_config(policy: Any, live_ctx: dict) -> dict:
    """Effective call-surface summary — never secrets, never prompts."""
    llm = getattr(policy, "llm", None)
    fn = getattr(llm, "effective_request_config", None)
    cfg = fn() if callable(fn) else {}
    client = getattr(policy, "client", None) or getattr(llm, "client", None)
    config = getattr(client, "config", None)
    if config is not None and getattr(config, "scientific", False):
        cfg.update(model=config.model, base_url=config.base_url, temperature=0, max_tokens=256,
                   enable_thinking=False, omit_none_optionals=True, max_input_tokens=config.max_input_tokens)
    return {
        "api_call_profile": live_ctx["api_call_profile"],
        "declared_smoke_overrides": dict(
            live_ctx.get("smoke_overrides") or {}),
        **cfg,
    }


async def _close_owned_policy(policy: Any) -> None:
    """Close a runner-created policy and any client it owns.

    Called on every exit path — normal completion, halt, loop errors and
    initialization failures — so AS1's private loop/thread cannot leak
    (R3-07). Injected policies are the caller's responsibility and are
    never passed here.
    """
    closer = getattr(policy, "aclose", None)
    if closer is None:
        closer = getattr(policy, "close", None)
    if closer is not None:
        maybe = closer()
        if inspect.iscoroutine(maybe):
            await maybe
    client = getattr(policy, "client", None)
    if client is not None and hasattr(client, "aclose"):
        await client.aclose()
    mock_http = getattr(policy, "mock_http_client", None)
    if mock_http is not None and hasattr(mock_http, "aclose"):
        await mock_http.aclose()


async def run_closed_loop(
    *,
    scenario: ScenarioConfig,
    wiring: dict[str, Any],
    run_dir: Path,
    config_dir: Path,
    repo_root: Path,
    resume_state: dict[str, Any] | None = None,
    physical_warmup: PhysicalWarmupArtifact | None = None,
    stop_at_s: int | None = None,
    max_ticks: int | None = None,
    policy: Any = None,
    live: bool = False,
    behavior_source: BehaviorSource | None = None,
    trace_names: set[str] | None = None,
    checkpoint_interval_ticks: int = 1,
    step_observer: Any = None,
    segment_observer: Any = None,
    observation_observer: Any = None,
) -> dict[str, Any]:
    """Execute the closed loop over ``scenario.horizon_s`` and write artifacts.

    Returns the ``status.json`` payload. All trace JSONL files, the manifest
    and the checkpoint live under ``run_dir`` (``outputs/<run_id>``).
    An injected behavior source owns input replay. Callers can restrict
    written traces and checkpoint cadence for paired offline runs. An optional
    synchronous observer receives each committed physics result and DR manager
    before the next boundary is processed. Normal
    completion and a configured early stop always write a checkpoint.
    """
    if resume_state is not None and physical_warmup is not None:
        raise ValueError("cannot resume and fork a physical warmup together")
    if stop_at_s is not None and not 0 < stop_at_s <= scenario.horizon_s:
        raise ValueError("stop_at_s outside scenario horizon")
    if checkpoint_interval_ticks < 1:
        raise ValueError("checkpoint_interval_ticks must be positive")
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_dir = run_dir / "trace"
    trace_dir.mkdir(exist_ok=True)
    append = resume_state is not None
    streams: dict[str, Any] = {}

    def emit(name: str, obj: Any) -> None:
        if trace_names is not None and name not in trace_names:
            return
        fh = streams.get(name)
        if fh is None:
            fh = open(trace_dir / f"{name}.jsonl",
                      "a" if append else "w", encoding="utf-8")
            streams[name] = fh
        payload = obj.model_dump(mode="json") if hasattr(obj, "model_dump") else obj
        fh.write(json.dumps(payload, sort_keys=True) + "\n")
        fh.flush()

    from ..behavior.episodes import EpisodeMemoryStore
    from ..replay.decision_policy import DecisionReplayPolicy, canonical_outputs
    from .resident_runtime import Intervention

    dt = scenario.decision_check_s
    horizon = stop_at_s or scenario.horizon_s
    run_id = scenario.run_id

    # --- components --------------------------------------------------------
    overrides = wiring.get("household_overrides")
    buildings = wiring.get("buildings")
    if buildings:
        from ..parameters.thermal.models import BuildingThermalParams
        buildings = {
            bid: BuildingThermalParams.model_validate(b)
            for bid, b in buildings.items()
        }
    params = params_from_scenario(
        scenario, household_overrides=overrides, buildings=buildings)

    backend = ThermalBackend(record_substeps=True)
    extra_ventilation = None
    ventilation_sha256 = None
    if "extra_ventilation" in wiring:
        extra_ventilation = ExtraVentilationSchedule.model_validate(wiring["extra_ventilation"])
        extra_ventilation.validate_clock(dt, scenario.horizon_s)
        if any(w.extra_ach_by_household for w in extra_ventilation.windows):
            schedule_json = json.dumps(extra_ventilation.model_dump(mode="json"), sort_keys=True)
            ventilation_sha256 = hashlib.sha256(schedule_json.encode("utf-8")).hexdigest()
    backend.reset(
        params, resume_state["thermal_backend"] if resume_state else initial_state_from_scenario(scenario),
        extra_ventilation=extra_ventilation,
    )
    ventilation_boundaries = backend.ventilation_boundaries

    comfort_profiles = [
        PersonComfortProfile(
            person_id=p.person_id,
            household_id=p.household_id,
            low_C=(p.comfort_low_C if p.comfort_low_C is not None else 19.0),
            high_C=(p.comfort_high_C if p.comfort_high_C is not None else 24.0),
            source="scenario.person",
        )
        for p in scenario.persons
    ]
    comfort = ComfortEvaluator()
    comfort.reset(comfort_profiles)

    resolver = ActionResolverSkeleton()
    source = behavior_source
    if source is None:
        source = make_behavior_source(
            wiring.get("source"), scenario, config_dir, repo_root)
    source.reset(scenario, None)
    physical_sha = physical_config_sha256(
        scenario, params, ventilation_sha256, getattr(source, "appliance_sha256", None)
    )

    owns_policy = policy is None
    live_ctx: dict | None = None
    try:
        if live:
            live_ctx = build_live_ctx(
                wiring, run_dir, config_dir, repo_root, run_id)
        if owns_policy:
            policy = make_policy(wiring.get("policy", "survey_feedback_v0"),
                                 scenario, config_dir, repo_root,
                                 live_ctx=live_ctx)
        # full SeedSpec passes through: wiring.seed_spec wins, else the
        # scenario's declared spec (incl. replicate_id and channels — R2-05).
        # wiring.replicate_id remains a deprecated shorthand override.
        if wiring.get("seed_spec"):
            seed_spec = dict(wiring["seed_spec"])
        else:
            seed_spec = scenario.seed_spec.model_dump()
            if wiring.get("replicate_id"):
                seed_spec["replicate_id"] = wiring["replicate_id"]
        # D11: the same profile records feed every policy kind. The LLM policy
        # only needs ids + namespace for the persona consistency check (D15);
        # the survey policy consumes the full trait records.
        profs = policy_profiles(wiring, scenario)
        from ..contracts import PolicyKind as _PolicyKind
        if getattr(policy, "policy_kind", None) == _PolicyKind.LLM:
            policy.reset({"persons": profs,
                          "id_namespace": scenario.id_namespace}, seed_spec)
        else:
            policy.reset(profs, seed_spec)

        # source kind "as1": frames come from the policy's live agent state
        if hasattr(source, "bind"):
            source.bind(policy)

        caps = params.capabilities()
        person_caps: dict[str, list[ActionType]] = {}
        hh_of = {h.household_id: h for h in scenario.households}
        for p in scenario.persons:
            # A person's effective capabilities = household-level actions +
            # building-level actions on their building (WCC offset lives in
            # building_actions — review A D5).
            acts = list(caps.household_actions.get(p.household_id, []))
            bid = hh_of[p.household_id].building_id
            if bid is not None:
                acts += caps.building_actions.get(bid, [])
            # HOLD is the no-op: implicitly available to every resident even
            # when not listed in scenario permissions.
            if ActionType.HOLD not in acts:
                acts.append(ActionType.HOLD)
            person_caps[p.person_id] = sorted(set(acts), key=lambda a: a.value)
        wiring = dict(wiring)
        wiring["_person_ids"] = [p.person_id for p in scenario.persons]
        wiring["profiles"] = profs
        # shared DR protocol state: ONE authoritative record per
        # (person, event) — participations, confirmed magnitudes and
        # companion controls live here, not inside any strategy (M6)
        dr_mgr = DRSessionManager(run_id)
        person_hh = {p.person_id: p.household_id for p in scenario.persons}
        if scenario.calendar_start is None:
            raise ValueError("scenario.calendar_start is required for calendar observations")
        cal_tz = ZoneInfo(scenario.calendar_timezone)
        cal_anchor = datetime.fromisoformat(scenario.calendar_start)
        cal_anchor = (cal_anchor.astimezone(cal_tz) if cal_anchor.tzinfo
                      else cal_anchor.replace(tzinfo=cal_tz))
        evaluation_start_s = (physical_warmup.state.elapsed_s if physical_warmup else
                              int((resume_state or {}).get("evaluation_start_s", 0)))
        intervention = Intervention(wiring, scenario, params, person_caps, cal_anchor,
                                    int(seed_spec.get("base_seed", 0)), evaluation_start_s)
        replay = isinstance(policy, DecisionReplayPolicy)
        if replay and policy.path.resolve() == (trace_dir / "decision_batches.jsonl").resolve():
            raise ValueError("Replay requires an independent output directory")
        if replay and policy.frozen != (intervention.arm == "D_frozen"):
            raise ValueError("Only D_frozen may replay a baseline counterfactual")
        if intervention.arm == "D_frozen" and not replay:
            raise ValueError("D_frozen requires decision_replay of the baseline")
        memory_enabled = getattr(policy, "memory_enabled", True)
        usual = (wiring.get("usual_evening_temp_C") or getattr(policy, "usual", None)
                 or (physical_warmup.usual_evening_temp_C if physical_warmup else None)
                 or (resume_state or {}).get("usual_evening_temp_C", {}))
        episodes = EpisodeMemoryStore(trace_dir / "episodes.jsonl", usual)
        if not resume_state and episodes.latest:
            raise ValueError("Fresh resident runs require a new episode history directory")
        if hasattr(policy, "memory"):
            policy.memory = episodes if memory_enabled else None
            policy.usual = usual
        if hasattr(policy, "usual_local_controls"):
            policy.usual_local_controls = {
                pid: local and ActionType.REQUEST_LOCAL_SETPOINT in person_caps[pid]
                for pid, local in intervention.local.items()
            }
        wiring_dr_events = intervention.offers
        if wiring_dr_events is None:
            wiring_dr_events = []

        # Interval boundaries (spec: DR arrivals, event times and control
        # expiries must split the integration interval — review A D11).
        static_boundaries = set(ventilation_boundaries)
        for d in wiring_dr_events + (intervention.windows if intervention.arm else []):
            for k in ("start_s", "end_s"):
                if d.get(k) is not None:
                    static_boundaries.add(int(d[k]))
        for e in wiring.get("events", []):
            v = e.get("effective_sim_s")
            if v is not None:
                static_boundaries.add(int(v))

        # weather: constant (declared) or EPW (time-varying per interval)
        from .weather import make_weather_provider
        weather_provider = make_weather_provider(
            scenario, wiring, config_dir, repo_root,
            household_overrides=overrides, thermal_params=params,
            calendar_start_dt=cal_anchor)

        def _calendar_at(elapsed_s: int) -> str:
            return (cal_anchor.astimezone(timezone.utc)
                    + timedelta(seconds=elapsed_s)).astimezone(cal_tz).isoformat()

        # --- resume ------------------------------------------------------------
        comfort_map: dict[str, ComfortState] = {
            p.person_id: ComfortState() for p in scenario.persons
        }
        last_outcomes: dict[str, ActionOutcome] = {}
        outcome_groups: dict[str, list[ActionOutcome]] = {}
        outcome_days: dict[str, str] = {}
        start_tick = 0
        elapsed0 = 0
        first_failure: str | None = None
        prev_snapshot: str | None = None
        control_expiries: set[int] = set()
        if physical_warmup is not None:
            elapsed0 = physical_warmup.state.elapsed_s
            if not 0 < elapsed0 < horizon:
                raise ValueError("warmup must precede evaluation on the same calendar")
            physical = physical_warmup.fork(
                config_sha256=physical_sha, weather=weather_provider.describe(),
                calendar_time=_calendar_at(elapsed0),
            )
            backend.restore(physical.model_dump())
            start_tick = physical.tick_id
            last_completed_delta = 0
        elif resume_state:
            if resume_state.get("comfort_map"):
                comfort_map = {
                    pid: ComfortState.model_validate(cs)
                    for pid, cs in resume_state["comfort_map"].items()
                }
            comfort.restore(resume_state.get("comfort_evaluator", {}))
            policy.restore(resume_state["resident_policy"])
            if "episodes" in resume_state:
                episodes.restore(resume_state["episodes"])
            outcome_days = resume_state.get("outcome_days", {})
            outcome_groups = {k: [ActionOutcome.model_validate(o) for o in values]
                              for k, values in resume_state.get("outcome_groups", {}).items()}
            source.restore(resume_state.get("behavior_source", {}))
            if resume_state.get("action_resolver"):
                resolver.restore(resume_state["action_resolver"])
            last_outcomes = {
                pid: ActionOutcome.model_validate(o)
                for pid, o in resume_state.get("last_outcomes", {}).items()
            }
            start_tick = int(resume_state["tick"]) + 1
            elapsed0 = int(resume_state.get("elapsed_s", start_tick * dt))
            previous_ventilation = resume_state.get("extra_ventilation_sha256")
            if previous_ventilation is not None and previous_ventilation != ventilation_sha256:
                raise ValueError("resume refused: the extra ventilation schedule changed")
            # An unconditioned warmup checkpoint can seed a run before its
            # first prescribed ventilation interval.
            if previous_ventilation is None and any(b < elapsed0 for b in ventilation_boundaries):
                raise ValueError("resume refused: checkpoint predates the applied ventilation schedule")
            first_failure = resume_state.get("first_failure")
            prev_snapshot = f"{run_id}:{start_tick - 1}" if start_tick else None
            control_expiries = set(
                int(v) for v in resume_state.get("control_expiries_s", []))
            last_completed_delta = int(resume_state.get("last_completed_delta_s", dt))
            # shared DR state: DR-enabled runs must carry their authoritative
            # session record; pre-repair checkpoints that reconstructed DR
            # from static wiring are REFUSED, not silently reinterpreted
            if wiring_dr_events:
                if resume_state.get("dr_sessions") is None:
                    raise ValueError(
                        "resume refused: checkpoint lacks dr_sessions for a "
                        "DR-enabled run (pre-M6 checkpoints did not persist "
                        "authoritative DR state); start a fresh run")
                dr_mgr.restore(resume_state["dr_sessions"])
            # weather identity bound at each checkpoint: resume must see the
            # same loaded input (R2-06). describe() reports load-time identity.
            weather_now = weather_provider.describe()
            weather_cp = resume_state.get("weather")
            if weather_cp is None:
                raise ValueError(
                    "resume refused: checkpoint predates weather-identity "
                    "binding; cannot verify unchanged input")
            diffs = {k: (weather_cp.get(k), weather_now.get(k))
                     for k in set(weather_cp) | set(weather_now)
                     if weather_cp.get(k) != weather_now.get(k)}
            if diffs:
                raise ValueError(
                    f"resume refused: weather input changed since checkpoint "
                    f"{diffs}")
            # live-smoke binding (M6): a live checkpoint may only continue
            # in live mode under the SAME api_call_profile — profile is an
            # experimental condition, mixing profiles in one run would
            # contaminate the behavior comparison
            live_cp = resume_state.get("live")
            if live_cp is not None:
                if live_ctx is None:
                    raise ValueError(
                        "resume refused: checkpoint was written by a "
                        "live-smoke run; resume it via the live entry "
                        "(resume --run-dir picks the mode up from the "
                        "manifest)")
                cp_profile = live_cp.get("api_call_profile")
                if cp_profile != live_ctx["api_call_profile"]:
                    raise ValueError(
                        f"resume refused: api_call_profile changed "
                        f"({cp_profile!r} -> "
                        f"{live_ctx['api_call_profile']!r}); start a new "
                        "run to change the call profile")
                # the shared ledger file is the spend authority; if it is
                # missing/stale the checkpoint counters are the floor —
                # never resume with LESS spend than the checkpoint saw
                cp_budget = live_cp.get("live_budget") or {}
                if int(cp_budget.get("attempts", 0)) > \
                        live_ctx["budget"].snapshot()["attempts"]:
                    live_ctx["budget"].restore(cp_budget)
            elif live_ctx is not None:
                raise ValueError(
                    "resume refused: this run is configured live-smoke "
                    "but the checkpoint carries no live binding")
            emit("checkpoints", {"resumed_from_tick": int(resume_state["tick"]),
                                 "elapsed_s": elapsed0})
            log.info("resumed at tick %d (elapsed_s=%d)", start_tick, elapsed0)
        else:
            last_completed_delta = 0

        step_count = 0
        energy_violations = 0
        tick = start_tick
        t = elapsed0
    except BaseException:
        if live_ctx:
            live_ctx["budget"].close()
        # init failure after policy construction (reset, source bind,
        # weather init, resume validation — R3-07): the runner owns
        # and must close it before propagating.
        if owns_policy:
            try:
                await _close_owned_policy(policy)
            except Exception:
                pass
        for fh in streams.values():
            try:
                fh.close()
            except Exception:
                pass
        raise
    try:
        while t < horizon:
            # variable dt: split the interval at the nearest upcoming boundary
            # (DR/event arrivals, control expiries) or the horizon (D11).
            local = datetime.fromisoformat(_calendar_at(t))
            local_s = local.hour * 3600 + local.minute * 60 + local.second
            day = local.date()
            future = [b for b in static_boundaries | control_expiries if b > t]
            dt_eff = int(min(dt, horizon - t, min(future) - t if future else dt))
            if intervention.arm or replay or hasattr(policy, "memory") or hasattr(policy, "set_previous_evening"):
                dt_eff = min(dt_eff, next(h * 3600 - local_s for h in (17, 19, 23, 24) if h * 3600 > local_s))
            if hasattr(source, "next_boundary_s"):
                dt_eff = min(dt_eff, source.next_boundary_s(t) - t)
            snapshot_id = f"{run_id}:{tick}"

            # 1. behavior frame (frozen input for this interval). The
            # coordinator is the single authority on message tick identity:
            # sources must not derive tick_id from elapsed/dt — variable-dt
            # interval splitting (DR arrivals, control expiry, short tails)
            # would regress it (R3-04). Override whatever the source set.
            frame = (await source.frame(t, dt_eff)).model_copy(
                update={"tick_id": tick})
            emit("behavior_frames", frame)
            beh = {h.household_id: h for h in frame.households}
            bstate = backend.state

            # 2. observations (frozen: physics/comfort/permissions/DR/events)
            targets_now = {
                hid: st.room_target_C
                for hid, st in bstate.households.items()}
            dr_mgr.sync(
                wiring_dr_events, t, wiring["_person_ids"],
                person_hh, targets_now, eligible=intervention.eligible)
            locks = intervention.locks(t)

            def project(pid: str, as_of=day):
                event = dr_mgr.project(pid)
                if (not memory_enabled and event and event.status in ("expired", "withdrawn", "declined")
                        and datetime.fromisoformat(_calendar_at(event.start_s or 0)).date() < as_of):
                    return None
                return event
            persons_obs: list[PersonObservation] = []
            for p in scenario.persons:
                hid = p.household_id
                b = beh.get(hid)
                st = bstate.households[hid]
                bid = hh_of[hid].building_id
                bst = getattr(bstate, "buildings", {}).get(bid) if bid else None
                perms = list(scenario.permissions.get(p.person_id, []))
                if ActionType.HOLD not in perms:
                    perms.append(ActionType.HOLD)
                pid = p.person_id
                authority = intervention.local[pid] and (hid not in locks or intervention.arm == "D_frozen")
                if not authority:
                    perms = [a for a in perms if a not in (
                        ActionType.REQUEST_LOCAL_SETPOINT, ActionType.ACCEPT_DR,
                        ActionType.DECLINE_DR, ActionType.WITHDRAW_DR)]
                see_outcome = memory_enabled or outcome_days.get(pid) == day.isoformat()
                if hasattr(policy, "set_previous_evening"):
                    prior = episodes.previous(pid, day)
                    policy.set_previous_evening(pid, prior.occupied_cold_degree_hours if prior else 0.0,
                                                bool(prior and prior.resident_action == "withdraw_dr"))
                persons_obs.append(PersonObservation(
                    person_id=p.person_id, household_id=hid,
                    building_id=bid,
                    current_activity=(
                        (b.person_activity or {}).get(p.person_id)
                        if b else None) or (b.activity_code if b else None),
                    # per-person presence: same derivation the comfort segments
                    # use (review A D10), None when the row is missing entirely
                    presence=(_person_segment_presence(b, p.person_id)
                              if b is not None else None),
                    indoor_temperature_C=st.t_air_C,
                    comfort_reference=ComfortReference(
                        low_C=(p.comfort_low_C if p.comfort_low_C is not None
                               else 19.0),
                        high_C=(p.comfort_high_C if p.comfort_high_C is not None
                                else 24.0),
                        source="scenario.person"),
                    comfort_state=comfort_map.get(
                        p.person_id, ComfortState()).model_copy(),
                    requested_setpoint_C=st.room_target_C,
                    current_applied_control=AppliedControl(
                        room_target_C=st.room_target_C,
                        terminal_opening=st.manual_opening,
                        wcc_offset_K=(getattr(bst, "wcc_offset_K", None)
                                      if bst is not None else None)),
                    previous_action_outcome=last_outcomes.get(pid) if see_outcome else None,
                    previous_action_outcomes=outcome_groups.get(pid, []) if see_outcome else [],
                    local_heating_authority=authority,
                    # device capabilities + phase-valid DR protocol actions
                    # (the protocol layer is not a physical channel)
                    control_capabilities=list(
                        person_caps.get(p.person_id, []))
                    + dr_mgr.protocol_capabilities(p.person_id),
                    control_permissions=perms,
                    dr_event=project(p.person_id),
                ))
            obs = ObservationBatch(
                schema_version=CONTRACT_VERSION, run_id=run_id,
                tick_id=tick, elapsed_s=t, snapshot_id=snapshot_id,
                previous_snapshot_id=prev_snapshot,
                # the last COMPLETED interval, not the one about to run (R2-02)
                observation_delta_s=last_completed_delta,
                calendar_time=_calendar_at(t),
                events=(_due_events(wiring, t, dt_eff) + intervention.signals(persons_obs, t)
                        + (source.wet_conflicts(t) if hasattr(source, "wet_conflicts") and
                           getattr(policy, "mode", None) in ("P1_MODE_M", "P1_MODE_F") else [])),
                persons=persons_obs)
            emit("observations", obs)
            if observation_observer is not None:
                observation_observer(obs, episodes)

            # 3-4. schedule then decide. The schedule's due set drives which
            # persons are invoked (contract step 3); persons whose household
            # had no frame row this tick are never asked to decide — they
            # cannot act on missing input (review A D12).
            schedule = policy.advance(obs)
            due_person_ids = [
                p.person_id for p in persons_obs
                if p.person_id in schedule.due_person_ids
                and p.household_id in beh]
            if due_person_ids:
                due_obs = obs.model_copy(update={
                    "persons": [p for p in persons_obs
                                if p.person_id in due_person_ids]})
                decisions: DecisionBatch = await policy.decide(due_obs)
            else:
                decisions = DecisionBatch(
                    schema_version=CONTRACT_VERSION, run_id=run_id,
                    tick_id=tick, elapsed_s=t, snapshot_id=snapshot_id,
                    decisions=[])
            emit("decision_batches", decisions)
            if decisions.decisions:
                for d in decisions.decisions:
                    emit("actions", d)

            # coordinator-visible policy failures (e.g. AS1 attempts exhausted
            # after retries): never report a clean completed run over them
            pol_failures = getattr(policy, "coordinator_failures", None)
            if pol_failures:
                on_fail = (wiring.get("on_policy_failure") or "degraded")
                if first_failure is None:
                    first_failure = (
                        "policy failures: "
                        + "; ".join(
                            f"{f.get('person_id')}:{f.get('reason_code')}"
                            f"x{f.get('attempts', '?')}" for f in pol_failures))
                if on_fail == "halt":
                    raise RuntimeError(first_failure)
                if on_fail != "degraded":
                    raise ValueError(
                        f"closed_loop.on_policy_failure {on_fail!r} unknown; "
                        "supported: degraded, halt")

            # 4b. DR protocol layer: consume accept/decline/withdraw intents,
            # confirm participation state, and mint the ONE companion
            # control per accepted/restored participation — the companions
            # go back through the normal device resolver path
            resident_fwd, companions, dr_outcomes = dr_mgr.process(
                decisions, obs, targets_now)
            for c in companions:
                emit("actions", c)

            # 5. deterministic resolve. With a VALID resident envelope the
            # companions join the same arbitration batch (one winner per
            # household, losers honestly conflict_lost — DR-02). An INVALID
            # resident batch can never mint or consume coordinator work:
            # companions then resolve in their own coordinator batch with
            # a correct, traceable current-batch identity (DR-01).
            env_ok = batch_matches_snapshot(decisions, obs)
            if env_ok:
                decisions.decisions = resident_fwd + companions
                controls, dev_outcomes = resolver.resolve(
                    decisions, obs)
            else:
                decisions.decisions = resident_fwd
                controls, dev_outcomes = resolver.resolve(
                    decisions, obs)
                if companions:
                    coord_batch = DecisionBatch(
                        schema_version=CONTRACT_VERSION, run_id=obs.run_id,
                        tick_id=obs.tick_id, elapsed_s=obs.elapsed_s,
                        snapshot_id=obs.snapshot_id, decisions=companions)
                    c2, o2 = resolver.resolve(coord_batch, obs)
                    controls.household_controls += c2.household_controls
                    controls.building_controls += c2.building_controls
                    controls.outcomes += o2
                    dev_outcomes += o2
            dr_mgr.note_outcomes(dev_outcomes)
            outcomes = dev_outcomes + dr_outcomes
            controls.compressor_locks = sorted(locks)
            emit("validated_controls", controls)
            for o in dev_outcomes:
                if o.applied_action is not None and \
                        o.applied_action.valid_until_s is not None:
                    control_expiries.add(int(o.applied_action.valid_until_s))

            # 6. physics over the committed interval
            weather_slice = weather_provider.slice_at(t, dt_eff)
            result: StepResult = backend.step(
                bstate, dt_eff, weather_slice, frame, controls)
            emit("step_results", result)
            if step_observer is not None:
                step_observer(result, dr_mgr)

            # 7. comfort over completed segments only
            nxt = result.next_state.households
            segments: list[ComfortSegment] = []
            for h in scenario.households:
                hid = h.household_id
                hb = beh.get(hid)
                ppl: dict[str, bool] = {}
                if hb is not None:
                    for p in scenario.persons:
                        if p.household_id != hid:
                            continue
                        pres = _person_segment_presence(hb, p.person_id)
                        if pres is not None:
                            ppl[p.person_id] = pres
                start = bstate.households[hid]
                air, mass = start.t_air_C, start.t_mass_C
                path = backend.temperature_paths.get(hid) or [(nxt[hid].T_air_C, nxt[hid].T_mass_C)]
                for j, (end_air, end_mass) in enumerate(path):
                    left = dt_eff * j / len(path)
                    right = dt_eff * (j + 1) / len(path)
                    seg = ComfortSegment(
                        household_id=hid, dt_s=right - left, local_start_s=local_s + left,
                        t_start_C=air, t_end_C=end_air, t_mass_start_C=mass,
                        t_mass_end_C=end_mass, persons_present=ppl,
                        household_occupied=hb.household_occupied if hb is not None else None,
                    )
                    segments.append(seg)
                    if trace_names is None or "comfort_segments" in trace_names:
                        emit("comfort_segments", dict(
                            seg.model_dump(), start_s=t + left, end_s=t + right,
                            setpoint_C=nxt[hid].room_target_C,
                        ))
                    air, mass = end_air, end_mass
            comfort_map = comfort.advance(comfort_map, segments)
            if replay or trace_names is None or "canonical_outputs" in trace_names:
                canonical = canonical_outputs(result, segments, comfort)
                if replay:
                    policy.verify(canonical)
                emit("canonical_outputs", canonical)
            if segment_observer is not None:
                segment_observer(segments)
            if wiring.get("policy") != "hold_targets":
                episodes.commit(day, persons_obs, segments, outcomes)

            # 8. feedback after the committed interval — DR projection is
            # the authoritative participation state at the interval's end
            # (boundary-splitting means t+dt can land exactly on an event
            # edge; expiring there queues the restore for the next tick)
            targets_after = {
                hid: st.room_target_C
                for hid, st in result.next_state.households.items()}
            dr_mgr.sync(
                wiring_dr_events, t + dt_eff, wiring["_person_ids"],
                person_hh, targets_after, eligible=intervention.eligible)
            fb = FeedbackBatch(
                schema_version=CONTRACT_VERSION, run_id=run_id,
                tick_id=tick + 1, elapsed_s=t + dt_eff,
                snapshot_id=f"{run_id}:{tick + 1}",
                action_outcomes=outcomes,
                persons=[FeedbackPerson(
                    person_id=p.person_id, household_id=p.household_id,
                    indoor_temperature_C=nxt[p.household_id].T_air_C,
                    comfort_reference=ComfortReference(
                        low_C=(p.comfort_low_C if p.comfort_low_C is not None
                               else 19.0),
                        high_C=(p.comfort_high_C if p.comfort_high_C is not None
                                else 24.0),
                        source="scenario.person"),
                    comfort_state=comfort_map.get(p.person_id),
                    current_applied_control=AppliedControl(
                        room_target_C=nxt[p.household_id].room_target_C),
                    dr_event=project(p.person_id, datetime.fromisoformat(_calendar_at(t + dt_eff)).date()),
                ) for p in scenario.persons])
            emit("feedback", fb)
            if dr_mgr.parts:
                emit("dr_sessions", {
                    "tick": tick, "elapsed_s": t,
                    "participations": dr_mgr.trace_record(),
                })
            policy.ingest_feedback(fb)
            grouped: dict[str, list[ActionOutcome]] = {}
            for o in outcomes:
                grouped.setdefault(o.requested_action.person_id, []).append(o)
            for pid, group in grouped.items():
                outcome_days[pid] = day.isoformat()
                outcome_groups[pid] = group
                last_outcomes[pid] = next((o for o in group if o.status.value in ("rejected", "clipped")), group[-1])

            for hh in result.households:
                if hh.hvac_final_energy_kWh.total_kWh() < 0:
                    first_failure = first_failure or (
                        f"negative energy at tick {tick} {hh.household_id}")
                resid = hh.energy_balance_residual_J
                if resid is not None:
                    scale = max(abs(hh.storage_change_J or 0.0),
                                abs(hh.thermal_delivered_kWh) * 3.6e6, 1.0)
                    if abs(resid) > 1e-6 * scale:
                        energy_violations += 1
                        log.warning("energy residual %.3g J at tick %d %s",
                                    resid, tick, hh.household_id)

            # 9. atomic checkpoint of the completed interval
            should_checkpoint = (
                (tick + 1) % checkpoint_interval_ticks == 0
                or t + dt_eff >= horizon
                or (max_ticks is not None and step_count + 1 >= max_ticks)
            )
            if should_checkpoint:
                cp = {
                    "schema_version": CONTRACT_VERSION,
                    "run_id": run_id, "tick": tick, "elapsed_s": t + dt_eff,
                    "completed_s": t + dt_eff,
                    "calendar_time": _calendar_at(t + dt_eff),
                    "physical_config_sha256": physical_sha,
                    "policy_clock_s": t + dt_eff,
                    "snapshot_id": f"{run_id}:{tick + 1}",
                    "thermal_backend": backend.snapshot(),
                    "comfort_evaluator": comfort.snapshot(),
                    "comfort_map": {pid: cs.model_dump(mode="json")
                                    for pid, cs in comfort_map.items()},
                    "resident_policy": policy.snapshot(),
                    "episodes": episodes.snapshot(),
                    "evaluation_start_s": evaluation_start_s,
                    "usual_evening_temp_C": usual,
                    "outcome_days": outcome_days,
                    "outcome_groups": {k: [o.model_dump(mode="json") for o in v]
                                       for k, v in outcome_groups.items()},
                    "behavior_source": source.snapshot(),
                    "action_resolver": resolver.snapshot(),
                    "dr_sessions": dr_mgr.snapshot(),
                    "control_expiries_s": sorted(control_expiries),
                    "last_completed_delta_s": dt_eff,
                    "weather": weather_provider.describe(),
                    "first_failure": first_failure,
                    "live": ({
                        "api_call_profile": live_ctx["api_call_profile"],
                        "effective_request_config": _live_request_config(
                            policy, live_ctx),
                        "live_budget": live_ctx["budget"].snapshot(),
                    } if live_ctx is not None else None),
                    "last_outcomes": {
                        pid: o.model_dump(mode="json")
                        for pid, o in last_outcomes.items()},
                }
                if ventilation_sha256 is not None:
                    cp["extra_ventilation_sha256"] = ventilation_sha256
                _write_checkpoint(run_dir, cp)
                emit("checkpoints", {
                    "tick": tick + 1, "elapsed_s": t + dt_eff, "path": "checkpoint.json",
                    "snapshot_id": cp["snapshot_id"],
                    "components": ["thermal_backend", "comfort_evaluator",
                                   "resident_policy", "behavior_source",
                                   "action_resolver", "dr_sessions"],
                })

            last_completed_delta = dt_eff
            prev_snapshot = snapshot_id
            step_count += 1
            tick += 1
            t += dt_eff
            if max_ticks is not None and step_count >= max_ticks:
                log.info("stopping early at tick %d (max_ticks)", tick)
                break
            if tick % 48 == 0:
                log.info("tick=%d elapsed_s=%d", tick, t)

    finally:
        if live_ctx:
            live_ctx["budget"].close()
        for fh in streams.values():
            fh.close()
        # resource ownership: the caller keeps ownership of an injected
        # policy (its private loop/thread may outlive a run for inspection
        # and follow-up calls — as1 tests do exactly that); the runner only
        # closes what it created itself
        if owns_policy:
            try:
                await _close_owned_policy(policy)
            except Exception:
                log.warning("policy cleanup raised during teardown",
                            exc_info=True)

    if replay and t >= scenario.horizon_s:
        policy.finish()
    status = {
        "run_id": run_id,
        "decision_counts": dict(getattr(policy, "counts", {})),
        "thermal_model": scenario.thermal_model.value,
        "status": ("completed" if t >= horizon else "partial")
        if first_failure is None else "degraded",
        "mode": "live-smoke" if live else "offline",
        "steps": step_count,
        "first_failure": first_failure,
        "energy_balance_violations": energy_violations,
        "completed_s": t,
        "policy": (wiring.get("policy") or "survey_feedback_v0")
        if isinstance(wiring.get("policy"), str)
        else wiring.get("policy", {}).get("kind", "survey_feedback_v0"),
        "source": "synthetic_constant"
        if wiring.get("source") in (None, "synthetic_constant")
        else (wiring.get("source") or {}).get("kind"),
        "weather": getattr(weather_provider, "describe", lambda: {})(),
        "artifacts": {
            "trace_dir": str(trace_dir),
            "checkpoint": str(run_dir / "checkpoint.json"),
        },
        "live": ({
            "api_call_profile": live_ctx["api_call_profile"],
            "effective_request_config": _live_request_config(
                policy, live_ctx),
            "budget": live_ctx["budget"].summary(),
            "calls_log": str(run_dir / "llm_calls.jsonl"),
            "substitutes": {
                "llm_service": "real endpoint "
                               "(declared in policy.llm.base_url)",
                "environment_clock": "SimClockEnvironment (sim time)",
                "mobility/economy_rpc": "local doubles (no city RPC)",
                "embedding": ("DeterministicSparseEmbedding (hash-based stand-in)"
                              if hasattr(policy, "scripted_llm") else "disabled"),
                "thermal": scenario.thermal_model.value,
            },
            "note": "Authorized endpoint-backed closed loop",
        } if live_ctx is not None else None),
    }
    (run_dir / "status.json").write_text(json.dumps(status, indent=2))
    return status


# top-level keys a run/preflight config may legally declare; everything else
# is a misplaced key error (a top-level ``policy:`` was previously ignored —
# codex review finding)
_TOP_LEVEL_KEYS = {
    "scenario", "closed_loop", "outputs_dir",
    "data_root", "inputs", "agents",  # preflight data configs
}

# keys understood inside closed_loop:
_WIRING_KEYS = {
    "policy", "profiles", "source", "dr_events", "events",
    "household_overrides", "buildings", "seed_spec", "replicate_id",
    "benchmark", "replay", "weather", "on_policy_failure",
    "live_smoke", "extra_ventilation", "intervention", "heating_control", "usual_evening_temp_C",
}

# scenario.behavior_source is a declared-intent field; the wiring source
# kind must belong to the same family (or be omitted, in which case the
# declaration drives the default). generated_realtime declares the live
# agent-driven activity mode (R2-01): frames come from AS1 agent plans.
_SOURCE_FAMILY = {
    "synthetic_fixture": {"synthetic_constant"},
    "archived_trace": {"archived_trace", "hvac15min", "nonhvac_fast"},
    "generated_realtime": {"as1"},
}

# scenario.resident_policy is a contract PolicyKind enum; the wiring kind
# may be a concrete member of the declared family (as1 = the real
# AgentSociety EnergyAgent path for LLM residents).
_POLICY_FAMILY = {
    "llm": {"llm", "as1", "decision_only", "decision_replay"},
}


def load_wiring(path: Path) -> tuple[ScenarioConfig, dict[str, Any]]:
    """Parse a run config: ``scenario:`` is the frozen contract config; the
    remaining top-level ``closed_loop:`` key is M5 wiring (policy, source,
    DR/events, overrides) which is intentionally outside contract v0.1.

    Strictness (codex review): unknown top-level keys and unknown
    closed_loop keys are errors — a misspelled/misplaced field must fail
    loudly rather than silently fall back to defaults. Scenario-declared
    ``resident_policy``/``behavior_source`` act as the wiring defaults;
    an explicit wiring spec must agree with the declaration.
    """
    import yaml

    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    unknown = set(raw) - _TOP_LEVEL_KEYS
    if unknown:
        hints = ", ".join(
            f"{k!r} (did you mean closed_loop.{k}?)"
            if k in _WIRING_KEYS else repr(k)
            for k in sorted(unknown))
        raise ValueError(
            f"{Path(path).name}: unknown top-level config keys: {hints}")
    scenario = ScenarioConfig.model_validate(raw.get("scenario", raw))
    if scenario.calendar_start is None:
        raise ValueError(
            f"{Path(path).name}: scenario.calendar_start is required "
            "(closed-loop observations and weather anchoring need an "
            "authoritative start timestamp)")
    wiring = dict(raw.get("closed_loop") or {})
    bad = set(wiring) - _WIRING_KEYS
    if bad:
        raise ValueError(
            f"{Path(path).name}: unknown closed_loop keys: "
            f"{sorted(bad)}; supported: {sorted(_WIRING_KEYS)}")

    # declared source/policy take effect when the wiring does not
    # override them; an explicit wiring spec must not contradict them
    declared_policy = scenario.resident_policy.value
    pol = wiring.get("policy")
    pol_kind = pol.get("kind") if isinstance(pol, dict) else pol
    if pol is None:
        wiring["policy"] = declared_policy
    elif pol_kind is not None and pol_kind not in _POLICY_FAMILY.get(
            declared_policy, {declared_policy}):
        raise ValueError(
            f"{Path(path).name}: closed_loop.policy {pol_kind!r} conflicts "
            f"with scenario.resident_policy {declared_policy!r} (allowed: "
            f"{sorted(_POLICY_FAMILY.get(declared_policy, {declared_policy}))})")

    declared_src = scenario.behavior_source
    src = wiring.get("source")
    src_kind = src.get("kind") if isinstance(src, dict) else src
    if src is None:
        default_kind = {
            "synthetic_fixture": "synthetic_constant",
        }.get(declared_src, declared_src)
        wiring["source"] = default_kind
    else:
        allowed = _SOURCE_FAMILY.get(declared_src, {declared_src})
        if src_kind is not None and src_kind not in allowed:
            raise ValueError(
                f"{Path(path).name}: closed_loop.source.kind {src_kind!r} "
                f"conflicts with scenario.behavior_source "
                f"{declared_src!r} (allowed: {sorted(allowed)})")
    return scenario, wiring
