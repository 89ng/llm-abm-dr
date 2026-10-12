"""Target CLI (frozen at M0; see docs/handoff/tasks/M5_INTEGRATION_RCP.md).

    python -m urban_energy preflight --config configs/synthetic.yaml --offline
    python -m urban_energy replay   --config configs/synthetic.yaml --mode fast
    python -m urban_energy replay   --config configs/synthetic.yaml --mode paced \
        --sim-seconds-per-wall-second 600
    python -m urban_energy run      --config configs/llm_smoke.yaml --mode live-smoke
    python -m urban_energy resume   --run-dir outputs/RUN_ID
    python -m urban_energy benchmark --config configs/paired_comparison.yaml
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="urban_energy")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="offline import/path/schema/data checks")
    p_pre.add_argument("--config", required=True)
    p_pre.add_argument("--offline", action="store_true", default=True)
    p_pre.add_argument("--report", default=None, help="write JSON report to this path")

    p_replay = sub.add_parser("replay", help="timed trajectory replay (M3/M5)")
    p_replay.add_argument("--config", required=True)
    p_replay.add_argument("--mode", choices=["fast", "paced", "fault"], default="fast")
    p_replay.add_argument("--sim-seconds-per-wall-second", type=float, default=None)

    p_run = sub.add_parser("run", help="closed-loop simulation run")
    p_run.add_argument("--config", required=True)
    p_run.add_argument("--mode", choices=["offline", "offline-mock", "live-smoke"],
                       default="offline")
    p_run.add_argument(
        "--api-call-profile",
        choices=["original", "llm-abm-smoke"], default=None,
        help="request-parameter profile for live-smoke (default: the "
             "config's live_smoke.api_call_profile or 'original')")
    p_run.add_argument(
        "--print-request-config", action="store_true",
        help="print the effective request surface (no secrets/prompts) "
             "and exit without running")

    p_probe = sub.add_parser(
        "live-probe",
        help="stage A: synthetic request probe through the real endpoint "
             "stack under the shared live budget")
    p_probe.add_argument("--config", required=True)
    p_probe.add_argument(
        "--api-call-profile",
        choices=["original", "llm-abm-smoke"], default=None)

    p_resume = sub.add_parser("resume", help="resume a run from its checkpoint")
    p_resume.add_argument("--run-dir", required=True)

    p_bench = sub.add_parser("benchmark", help="paired comparison benchmark (M5)")
    p_bench.add_argument("--config", required=True)

    args = parser.parse_args(argv)

    if args.command == "preflight":
        from .preflight import run_preflight
        return run_preflight(args.config, report_path=args.report)

    if args.command == "run":
        if args.print_request_config:
            from .simulation.cli import request_config_preview
            import json as _json
            try:
                print(_json.dumps(request_config_preview(
                    args.config, args.api_call_profile), indent=2))
                return 0
            except Exception as e:
                print(f"preview failed: {e}", file=sys.stderr)
                return 2
        if args.mode == "offline-mock":
            from .simulation.mock_loop import run_mock
            return run_mock(args.config)
        if args.mode == "offline":
            from .simulation.cli import run_offline
            return run_offline(args.config)
        if args.mode == "live-smoke":
            from .simulation.cli import run_live_smoke
            return run_live_smoke(
                args.config, api_call_profile=args.api_call_profile)
        return 2

    if args.command == "live-probe":
        from .simulation.cli import live_probe
        return live_probe(
            args.config, api_call_profile=args.api_call_profile)

    if args.command == "resume":
        from .simulation.cli import resume_offline
        return resume_offline(args.run_dir)

    if args.command == "replay":
        from .simulation.cli import replay_offline
        return replay_offline(
            args.config, mode=args.mode,
            sim_rate=args.sim_seconds_per_wall_second)

    if args.command == "benchmark":
        from .simulation.cli import benchmark_offline
        return benchmark_offline(args.config)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
