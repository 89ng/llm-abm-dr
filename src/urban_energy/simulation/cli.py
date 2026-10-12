"""CLI glue for the M5 closed-loop runner (run / resume)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import resolve_repo_root
from ..contracts import CONTRACT_VERSION
from .runner import load_wiring, run_closed_loop


def _repo_root(config_path: Path) -> Path:
    return resolve_repo_root()


def _git_head(root: Path) -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip() or None
    except Exception:
        return None


def _write_manifest(run_dir: Path, config_path: Path,
                    scenario, wiring: dict,
                    input_base: Path | None = None,
                    repo_root: Path | None = None,
                    extra: dict | None = None) -> None:
    """Write run manifest incl. SHA-256 of every DECLARED+CONSUMED input.

    ``input_base``/``repo_root`` are the resolution bases the run itself
    used (the ORIGINAL config dir for benchmark arms — the frozen
    effective_config lives in the run dir, but the declared paths were
    resolved against the base config). A declared input that cannot be
    resolved+hashed is an error, never a silent omission (R4-02).
    """
    from ..config import resolve_path
    cfg_bytes = Path(config_path).read_bytes()
    base = Path(input_base) if input_base is not None \
        else Path(config_path).parent
    root = Path(repo_root) if repo_root is not None \
        else _repo_root(Path(config_path))
    input_hashes: dict[str, str] = {}
    unresolved: list[str] = []

    declared_inputs: list[tuple[str, str]] = []
    src = wiring.get("source")
    if isinstance(src, dict) and src.get("path"):
        declared_inputs.append(("source.path", str(src["path"])))
    epw_path = getattr(getattr(scenario, "weather", None), "epw_path", None)
    if epw_path:
        declared_inputs.append(("weather.epw_path", str(epw_path)))
    pol = wiring.get("policy")
    persona = pol.get("persona") if isinstance(pol, dict) else None
    if isinstance(persona, dict) and persona.get("path"):
        declared_inputs.append(("policy.persona.path", str(persona["path"])))

    for label, declared in declared_inputs:
        try:
            resolved = resolve_path(declared, base, root)
        except Exception as e:
            unresolved.append(f"{label}={declared!r} resolve failed: {e}")
            continue
        if not Path(resolved).exists():
            unresolved.append(f"{label}={declared!r} -> {resolved} missing")
            continue
        input_hashes[str(resolved)] = hashlib.sha256(
            Path(resolved).read_bytes()).hexdigest()
    if unresolved:
        raise ValueError(
            "manifest cannot record declared input hashes: "
            + "; ".join(unresolved))
    manifest = {
        "schema_version": CONTRACT_VERSION,
        "run_id": scenario.run_id,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "config_path": str(Path(config_path).resolve()),
        "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
        "git_head": _git_head(_repo_root(Path(config_path))),
        "scenario": {
            "horizon_s": scenario.horizon_s,
            "decision_check_s": scenario.decision_check_s,
            "equipment_mode": scenario.equipment_mode,
            "thermal_model": scenario.thermal_model,
            "seed": scenario.seed_spec.base_seed,
            "n_households": len(scenario.households),
            "n_persons": len(scenario.persons),
        },
        "policy": wiring.get("policy", "survey_feedback_v0"),
        "source": wiring.get("source", "synthetic_constant"),
        "input_hashes": input_hashes,
        **(extra or {}),
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


def run_offline(config_path: str) -> int:
    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    import yaml
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    from ..config import resolve_path
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"), cfg.parent, root)
    run_dir = out_base / scenario.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)
    _write_manifest(run_dir, cfg, scenario, wiring)

    try:
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=run_dir,
            config_dir=cfg.parent, repo_root=root))
    except Exception as e:
        log = logging.getLogger("urban_energy.simulation.cli")
        log.exception("run failed")
        (run_dir / "status.json").write_text(json.dumps({
            "run_id": scenario.run_id, "status": "failed", "error": str(e),
        }, indent=2))
        print(f"run failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1


def request_config_preview(config_path: str,
                           api_call_profile: str | None = None) -> dict:
    """Effective request surface WITHOUT credentials or prompts.

    Lets the reviewer diff ``original`` vs ``llm-abm-smoke`` before any
    real call: which extra_body keys the smoke profile would inject, the
    declared limits, and that service/model/concurrency are unchanged by
    the profile switch.
    """
    cfg = Path(config_path).resolve()
    scenario, wiring = load_wiring(cfg)
    live = dict(wiring.get("live_smoke") or {})
    profile = api_call_profile or str(
        live.get("api_call_profile") or "original")
    if profile not in ("original", "llm-abm-smoke"):
        raise ValueError(
            f"api_call_profile must be 'original' or 'llm-abm-smoke', "
            f"got {profile!r}")
    pol = wiring.get("policy") or {}
    llm = dict(pol.get("llm") or {}) if isinstance(pol, dict) else {}
    smoke = dict(live.get("smoke_overrides") or {})
    return {
        "run_id": scenario.run_id,
        "api_call_profile": profile,
        "service": {
            "base_url": llm.get("base_url"),
            "model": llm.get("model"),
            "api_key_env": llm.get("api_key_env", "RCP_API_KEY"),
            "mode": llm.get("mode", "scripted"),
        },
        "concurrency": {
            "max_in_flight": int(llm.get("max_in_flight", 1)),
            "account_max_in_flight": int(
                llm.get("account_max_in_flight", 1)),
        },
        "declared_smoke_overrides": smoke,
        "applied_overrides": (
            smoke if profile == "llm-abm-smoke" else {}),
        "budget_limits": dict(live.get("budget") or {}),
        "notes": [
            "profile changes ONLY the injected request-parameter "
            "overrides; endpoint/model/credentials/budget/concurrency "
            "are independent of it",
            "no API key, messages or prompt content in this preview",
        ],
    }


def run_live_smoke(config_path: str,
                   api_call_profile: str | None = None) -> int:
    """``run --mode live-smoke``: the only entry that may hit a real
    provider. Enforces a declared live_smoke block and the endpoint
    policy mode; budget/profile are bound into manifest+checkpoint."""
    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    if api_call_profile:
        live = dict(wiring.get("live_smoke") or {})
        live["api_call_profile"] = api_call_profile
        wiring = dict(wiring)
        wiring["live_smoke"] = live
    pol = wiring.get("policy") or {}
    llm_mode = (pol.get("llm") or {}).get("mode") \
        if isinstance(pol, dict) else None
    if llm_mode != "endpoint":
        print("live-smoke requires policy.llm.mode: endpoint — the "
              "scripted/mock doubles belong to the offline path",
              file=sys.stderr)
        return 2
    if not wiring.get("live_smoke"):
        print("live-smoke requires a closed_loop.live_smoke block "
              "(api_call_profile + shared budget)", file=sys.stderr)
        return 2

    import yaml
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    from ..config import resolve_path
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"),
                            cfg.parent, root)
    run_dir = out_base / scenario.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)
    _write_manifest(run_dir, cfg, scenario, wiring, extra={
        "mode": "live-smoke",
        "live": {
            "api_call_profile":
                wiring["live_smoke"].get("api_call_profile", "original"),
            "request_config_preview": request_config_preview(
                str(cfg), api_call_profile),
        },
    })

    try:
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=run_dir,
            config_dir=cfg.parent, repo_root=root, live=True))
    except Exception as e:
        log = logging.getLogger("urban_energy.simulation.cli")
        log.exception("live-smoke run failed")
        (run_dir / "status.json").write_text(json.dumps({
            "run_id": scenario.run_id, "status": "failed",
            "mode": "live-smoke", "error": str(e),
        }, indent=2))
        print(f"live-smoke run failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1


# -- stage A: synthetic request probe ---------------------------------------
#
# Fixed synthetic dialog sequence exercising the original call surface:
# free text, explicit JSON response_format, real tools+tool_choice, the
# thinking/provider_options channel and a deliberate 400 (error path).
# Every request goes through the same LLMClient -> budget gate ->
# metrics path as stages B/C; no persona or real content is sent.

_LIVE_PROBE_REQUESTS = [
    {
        "name": "plain_text",
        "kwargs": {
            "dialog": [
                {"role": "system",
                 "content": "You are a JSON-free test responder."},
                {"role": "user",
                 "content": "Reply with the single word READY."},
            ],
            "temperature": 0.0,
            "max_tokens": 32,
        },
        "expect": "text",
    },
    {
        "name": "json_object",
        "kwargs": {
            "dialog": [
                {"role": "user",
                 "content": 'Return {"status": "ok", "n": 1} as JSON.'},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
            "max_tokens": 64,
        },
        "expect": "json",
    },
    {
        "name": "tool_call_forced",
        "kwargs": {
            "dialog": [
                {"role": "user",
                 "content": "Set the room setpoint to 21.5 C now."},
            ],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "request_local_setpoint",
                    "description": "Request a new room setpoint.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "setpoint_C": {"type": "number"},
                            "reason": {"type": "string"},
                        },
                        "required": ["setpoint_C"],
                    },
                },
            }],
            "tool_choice": {
                "type": "function",
                "function": {"name": "request_local_setpoint"},
            },
            "temperature": 0.0,
            "max_tokens": 128,
        },
        "expect": "tool_call",
    },
    {
        "name": "thinking_channel",
        "kwargs": {
            "dialog": [
                {"role": "user", "content": "Say OK."},
            ],
            "provider_options": {
                "chat_template_kwargs": {"enable_thinking": False}},
            "temperature": 0.0,
            "max_tokens": 16,
        },
        "expect": "text",
    },
    {
        "name": "error_400",
        "kwargs": {
            "dialog": [
                {"role": "user", "content": "x"},
            ],
            "temperature": 0.0,
            "max_tokens": -1,  # deliberately invalid → permanent 4xx
        },
        "expect": "error",
    },
]


def live_probe(config_path: str,
               api_call_profile: str | None = None) -> int:
    """Stage A: issue the fixed synthetic request sequence through the
    real endpoint stack (same client/budget/profile wiring as runs) and
    record every attempt under the shared round budget."""
    from ..behavior.llm.as1_live import RealAS1LLM
    from ..behavior.llm.client import (
        LLMClient,
        LLMClientConfig,
        RetryPolicy,
    )
    from .runner import build_live_ctx

    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    if api_call_profile:
        live = dict(wiring.get("live_smoke") or {})
        live["api_call_profile"] = api_call_profile
        wiring = dict(wiring)
        wiring["live_smoke"] = live
    pol = wiring.get("policy") or {}
    llm_cfg = dict(pol.get("llm") or {}) if isinstance(pol, dict) else {}
    if llm_cfg.get("mode") != "endpoint":
        print("live-probe requires policy.llm.mode: endpoint",
              file=sys.stderr)
        return 2
    if not wiring.get("live_smoke"):
        print("live-probe requires a closed_loop.live_smoke block",
              file=sys.stderr)
        return 2

    import yaml
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    from ..config import resolve_path
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"),
                            cfg.parent, root)
    run_dir = out_base / f"{scenario.run_id}-probe"
    run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)

    try:
        live_ctx = build_live_ctx(
            wiring, run_dir, cfg.parent, root,
            f"{scenario.run_id}-probe")
    except Exception as e:
        print(f"live-probe setup failed: {e}", file=sys.stderr)
        return 2

    client = LLMClient(
        LLMClientConfig(
            model=llm_cfg["model"],
            base_url=llm_cfg["base_url"],
            api_key=llm_cfg.get("api_key") or "",
            api_key_env=llm_cfg.get("api_key_env") or "RCP_API_KEY",
            max_in_flight=int(llm_cfg.get("max_in_flight", 1)),
            account_max_in_flight=int(
                llm_cfg.get("account_max_in_flight", 1)),
            queue_timeout_s=float(llm_cfg.get("queue_timeout_s", 300.0)),
            deadline_s=float(llm_cfg.get("deadline_s", 300.0)),
            attempt_timeout_s=float(llm_cfg.get("attempt_timeout_s", 60.0)),
            retry=RetryPolicy(
                max_attempts=int(llm_cfg.get("max_attempts", 3))),
            attempt_gate=live_ctx["budget"].gate,
            metrics=live_ctx["metrics"],
            debug_payload_dir=live_ctx.get("debug_payload_dir"),
        ))
    adapter = RealAS1LLM(
        client,
        api_call_profile=live_ctx["api_call_profile"],
        smoke_overrides=live_ctx.get("smoke_overrides"),
        run_id=f"{scenario.run_id}-probe",
    )

    results: list[dict[str, Any]] = []
    stopped: str | None = None

    async def _run() -> None:
        nonlocal stopped
        for req in _LIVE_PROBE_REQUESTS:
            adapter.current_tick = 0
            adapter.current_stage = f"probe:{req['name']}"
            entry: dict[str, Any] = {"name": req["name"],
                                     "expect": req["expect"]}
            try:
                out = await adapter.atext_request(**req["kwargs"])
                if isinstance(out, str):
                    entry["outcome"] = "text"
                    entry["chars"] = len(out)
                    entry["head"] = out[:200]
                else:
                    entry["outcome"] = "chat_completion"
                    msg = out.choices[0].message
                    entry["tool_calls"] = [
                        {"name": tc.function.name,
                         "arguments": tc.function.arguments}
                        for tc in (msg.tool_calls or [])]
                    entry["content"] = msg.content
            except Exception as e:  # noqa: BLE001 - recorded, not raised
                entry["outcome"] = "error"
                entry["error_type"] = type(e).__name__
                entry["error"] = str(e)[:400]
                if type(e).__name__ == "LiveBudgetExhausted":
                    stopped = getattr(e, "reason", "budget")
                    results.append(entry)
                    break
            results.append(entry)

    async def _main() -> None:
        try:
            await _run()
        finally:
            await client.aclose()

    asyncio.run(_main())

    report = {
        "run_id": f"{scenario.run_id}-probe",
        "mode": "live-smoke-probe",
        "api_call_profile": live_ctx["api_call_profile"],
        "effective_request_config": adapter.effective_request_config(),
        "stopped_reason": stopped,
        "results": results,
        "budget": live_ctx["budget"].summary(),
        "calls_log": str(run_dir / "llm_calls.jsonl"),
    }
    (run_dir / "probe_results.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str))
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    # probe "passed" when every request produced its expected outcome
    # kind (errors count only for the deliberate error probe)
    ok = stopped is None and all(
        (r["outcome"] == "error") == (r["expect"] == "error")
        for r in results) and len(results) == len(_LIVE_PROBE_REQUESTS)
    return 0 if ok else 1


def replay_offline(config_path: str, mode: str = "fast",
                   sim_rate: float | None = None) -> int:
    """Timed replay of a BehaviorSource through the transport into the
    FrameCollector (M3 Replayer). Writes committed frames + manifest."""
    import yaml
    from ..config import resolve_path
    from ..contracts import to_json
    from ..replay.replayer import Replayer, ReplayConfig
    from ..replay.transport import FaultSpec
    from .sources import make_behavior_source

    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    source = make_behavior_source(
        wiring.get("source"), scenario, cfg.parent, root)
    source.reset(scenario)

    rspec = dict(wiring.get("replay") or {})
    fault = None
    if mode == "fault":
        fault = FaultSpec(**(rspec.get("fault") or {}))
    src_spec = wiring.get("source")
    final_hold = int(src_spec.get("final_hold_s", 600)) \
        if isinstance(src_spec, dict) else 600
    rcfg = ReplayConfig(
        run_id=scenario.run_id,
        dt_s=int(rspec.get("dt_s", scenario.decision_check_s)),
        horizon_s=int(rspec.get("horizon_s", scenario.horizon_s)),
        transport=mode,
        sim_seconds_per_wall_second=sim_rate,
        fault=fault,
        final_hold_s=final_hold,
        id_namespace=scenario.id_namespace,
    )

    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"),
                            cfg.parent, root)
    run_dir = out_base / f"{scenario.run_id}-replay-{mode}"
    run_dir.mkdir(parents=True, exist_ok=True)

    rep = Replayer(source, rcfg)
    result = asyncio.run(rep.run())

    with open(run_dir / "behavior_frames.jsonl", "w", encoding="utf-8") as fh:
        for c in result.collector.commits:
            fh.write(to_json(c.frame) + "\n")
    manifest = dict(result.manifest)
    manifest["config_sha256"] = hashlib.sha256(
        cfg.read_bytes()).hexdigest()
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    status = {
        "run_id": scenario.run_id, "mode": mode,
        "status": "completed" if not result.truncated else "truncated",
        "ticks_committed": len(result.collector.commits),
        "lines_emitted": result.lines_emitted,
        "duplicates": result.collector.duplicates,
        "rejected": len(result.collector.rejected),
        "artifacts": {"run_dir": str(run_dir)},
    }
    (run_dir / "status.json").write_text(json.dumps(status, indent=2))
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1


def benchmark_offline(config_path: str) -> int:
    """Paired comparison: run the identical closed loop under each policy in
    ``closed_loop.benchmark.policies`` (same scenario, source, seed) and emit
    a side-by-side metrics comparison. This is the fairness harness for the
    LLM-vs-survey comparison (D11: same observations/permissions/physics)."""
    import yaml
    from ..config import resolve_path

    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    bspec = dict(wiring.get("benchmark") or {})
    policies = bspec.get("policies") or ["survey_feedback_v0"]
    if isinstance(policies, str):
        policies = [policies]

    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"),
                            cfg.parent, root)

    # D11/R2-05: normalize the shared profile records ONCE before building
    # arms — the identical mapped household/person records feed every arm;
    # an arm that only names a policy kind must not silently fall back to
    # scenario defaults. Algorithm params stay per-arm (explicit override).
    from .runner import policy_profiles
    shared_profiles = policy_profiles(wiring, scenario)

    from .runner import _POLICY_FAMILY

    def _declared_policy_for(kind: str) -> str:
        """Map a concrete wiring kind to the scenario.resident_policy
        declaration whose family contains it (as1 -> llm)."""
        for declared, members in _POLICY_FAMILY.items():
            if kind in members:
                return declared
        return kind

    def _freeze_input_paths(node: Any) -> Any:
        """Normalize config input paths to absolute at freeze time so the
        effective config resolves identically from any cwd/run dir (R3-03).
        ``resolve_path`` handles relative (vs the ORIGINAL config dir) and
        ``@root/`` values."""
        from ..config import resolve_path
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if isinstance(v, str) and (
                        k == "path" or k.endswith("_path")
                        or k == "outputs_dir"):
                    out[k] = str(resolve_path(v, cfg.parent, root))
                else:
                    out[k] = _freeze_input_paths(v)
            return out
        if isinstance(node, list):
            return [_freeze_input_paths(v) for v in node]
        return node

    runs: list[dict] = []
    for i, pspec in enumerate(policies):
        # pin profiles into the arm's policy spec unless the arm explicitly
        # declares its own (named ablation)
        if isinstance(pspec, str):
            arm_policy: Any = ({"kind": pspec, "profiles": shared_profiles}
                               if shared_profiles else pspec)
        else:
            arm_policy = dict(pspec)
            if shared_profiles and not arm_policy.get("profiles"):
                arm_policy["profiles"] = shared_profiles
        arm = wiring | {"policy": arm_policy}
        arm_name = (pspec if isinstance(pspec, str)
                    else str(pspec.get("kind", f"arm{i}")))
        arm_kind = (arm_policy.get("kind") if isinstance(arm_policy, dict)
                    else arm_policy)
        run_dir = out_base / f"{scenario.run_id}-bench-{i}-{arm_name}"
        run_dir.mkdir(parents=True, exist_ok=True)
        # freeze the arm's EFFECTIVE config for resume + audit (R2-04):
        # manifest points at this file, not the base benchmark config.
        # The scenario declaration is synced to the arm's policy family so
        # the frozen file passes load_wiring's consistency check on its own
        # (R3-02); input paths are normalized to absolute so resume reads
        # the same inputs from the arm dir (R3-03).
        arm_declared = _declared_policy_for(str(arm_kind))
        from ..contracts import PolicyKind as _PK
        try:
            arm_scenario = scenario.model_copy(
                update={"resident_policy": _PK(arm_declared)})
        except ValueError:
            arm_scenario = scenario  # unmapped kind: keep base declaration
        # the frozen file records the declaration the arm ACTUALLY ran
        # under — never an unmapped kind that would fail its own
        # load_wiring (frozen configs must be self-consistent)
        arm_cfg = _freeze_input_paths(
            {"scenario": yaml.safe_load(yaml.safe_dump(
                 raw.get("scenario"))) | {
                 "resident_policy": arm_scenario.resident_policy.value},
             "closed_loop": arm,
             "outputs_dir": raw.get("outputs_dir")})
        # note: only run-relevant top-level keys are frozen; preflight-only
        # keys (data_root, inputs, agents) are intentionally not copied
        eff_path = run_dir / "effective_config.yaml"
        eff_path.write_text(yaml.safe_dump(
            arm_cfg, sort_keys=False), encoding="utf-8")
        _write_manifest(run_dir, eff_path, arm_scenario, arm,
                        input_base=cfg.parent, repo_root=root)
        try:
            status = asyncio.run(run_closed_loop(
                scenario=arm_scenario, wiring=arm, run_dir=run_dir,
                config_dir=cfg.parent, repo_root=root))
        except Exception as e:
            print(f"benchmark arm {arm_name!r} failed: {e}", file=sys.stderr)
            return 1
        runs.append({"arm": arm_name, "policy": pspec,
                     "status": status, "run_dir": run_dir})

    comparison = {"run_id": scenario.run_id, "arms": []}
    for r in runs:
        trace = Path(r["run_dir"]) / "trace"
        metrics: dict[str, Any] = {
            "policy": r["arm"],
            "status": r["status"].get("status"),
            "steps": r["status"].get("steps"),
            "completed_s": r["status"].get("completed_s"),
            "first_failure": r["status"].get("first_failure"),
            "energy_balance_violations":
                r["status"].get("energy_balance_violations"),
        }
        energy = 0.0
        unmet: dict[str, float] = {}
        step_f = trace / "step_results.jsonl"
        if step_f.exists():
            for line in step_f.read_text().splitlines():
                rec = json.loads(line)
                for hh in rec.get("households", []):
                    e = hh.get("hvac_final_energy_kWh") or {}
                    energy += float(e.get("total_kWh")
                                    or sum(float(v) for v in e.values()
                                           if isinstance(v, (int, float))))
                    for k, v in hh.items():
                        if k.startswith("unmet_") and isinstance(v, (int, float)):
                            unmet[k] = unmet.get(k, 0.0) + float(v)
        metrics["hvac_total_kWh"] = round(energy, 6)
        metrics["unmet_totals_K"] = {k: round(v, 6) for k, v in unmet.items()}
        degree_hours: dict[str, float] = {}
        outcome_counts: dict[str, int] = {}
        fb_f = trace / "feedback.jsonl"
        if fb_f.exists():
            last = fb_f.read_text().splitlines()
            if last:
                for p in json.loads(last[-1]).get("persons", []):
                    cs = p.get("comfort_state") or {}
                    degree_hours[p["person_id"]] = cs.get(
                        "occupied_degree_hours")
        oc_f = trace / "validated_controls.jsonl"
        if oc_f.exists():
            for line in oc_f.read_text().splitlines():
                for o in json.loads(line).get("outcomes", []):
                    outcome_counts[o["status"]] = \
                        outcome_counts.get(o["status"], 0) + 1
        metrics["final_occupied_degree_hours"] = degree_hours
        metrics["action_outcome_counts"] = outcome_counts
        comparison["arms"].append(metrics)

    out = out_base / f"{scenario.run_id}-benchmark"
    out.mkdir(parents=True, exist_ok=True)
    (out / "comparison.json").write_text(
        json.dumps(comparison, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(comparison, indent=2, sort_keys=True))
    failed = [r for r in runs if r["status"].get("status") != "completed"]
    return 1 if failed else 0


def resume_offline(run_dir_str: str) -> int:
    run_dir = Path(run_dir_str).resolve()
    ckpt_path = run_dir / "checkpoint.json"
    manifest_path = run_dir / "manifest.json"
    if not ckpt_path.exists() or not manifest_path.exists():
        print("resume requires checkpoint.json and manifest.json in --run-dir",
              file=sys.stderr)
        return 2
    checkpoint = json.loads(ckpt_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # resume validation (review A D8): refuse to continue a checkpoint under
    # a different run id, schema version, or edited config file.
    errors: list[str] = []
    if checkpoint.get("run_id") != manifest.get("run_id"):
        errors.append(
            f"checkpoint run_id {checkpoint.get('run_id')!r} != manifest "
            f"run_id {manifest.get('run_id')!r}")
    for where, obj in (("checkpoint", checkpoint), ("manifest", manifest)):
        if obj.get("schema_version") != CONTRACT_VERSION:
            errors.append(
                f"{where} schema_version {obj.get('schema_version')!r} "
                f"!= {CONTRACT_VERSION!r}")
    cfg = Path(manifest["config_path"])
    if not cfg.exists():
        errors.append(f"config file missing: {cfg}")
    elif hashlib.sha256(cfg.read_bytes()).hexdigest() != \
            manifest.get("config_sha256"):
        errors.append(
            "config file changed since the run started "
            "(config_sha256 mismatch)")
    if errors:
        for e in errors:
            print(f"resume refused: {e}", file=sys.stderr)
        return 2

    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"resume refused: config invalid: {e}", file=sys.stderr)
        return 2
    if scenario.run_id != manifest["run_id"]:
        print("resume refused: scenario run_id changed in config",
              file=sys.stderr)
        return 2
    # policy identity bound at manifest time (R2-04): resuming a benchmark
    # arm must replay THAT arm's frozen config, not silently switch policy
    def _policy_kind(spec) -> str:
        return spec if isinstance(spec, str) else str(
            (spec or {}).get("kind", "survey_feedback_v0"))
    man_kind = _policy_kind(manifest.get("policy"))
    loaded_kind = _policy_kind(wiring.get("policy"))
    if man_kind != loaded_kind:
        print(f"resume refused: manifest policy {man_kind!r} != "
              f"config policy {loaded_kind!r}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)
    try:
        # live-smoke runs resume through the same entry; the runner's
        # resume binding enforces the checkpoint-bound api_call_profile
        # and continues (never resets) the shared round budget
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=run_dir,
            config_dir=cfg.parent, repo_root=root,
            resume_state=checkpoint,
            live=(manifest.get("mode") == "live-smoke")))
    except Exception as e:
        print(f"resume failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1
