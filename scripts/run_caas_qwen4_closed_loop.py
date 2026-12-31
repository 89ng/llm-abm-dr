"""Container-local supervisor. No cluster orchestration or remote transports.

Example inside an already allocated container
    python scripts/run_caas_qwen4_closed_loop.py --ampere --model-dir /models/q4 \
        --python /sim/.venv/bin/python --config shard.yaml --output /results/shard
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path

MODEL = "Qwen/Qwen4-35B-A3B-FP8"
REVISION = "96ea0a8503cae69ab63ba4710bce595e50d2998e"
CATALOG_SHA256 = "33971dc177fb31dc34b3b082838562d70bfef7b49efa81cdcab2083b62e433a3"
ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "gate4.v1": ("gate4", 6, 3600),
    "bs2027.v1": ("bs2027", 32, 7200),
}


def suite_profile(path: Path) -> tuple[str, int, int]:
    manifest = json.loads(path.read_text())
    profile = SUITES.get(manifest.get("schema"))
    if not profile or manifest.get("wall_cap_s") != profile[2]:
        raise ValueError("Unknown suite or incorrect hard wall cap")
    return profile


def verify_model(root: Path, catalog: Path) -> None:
    raw = catalog.read_bytes()
    if hashlib.sha256(raw).hexdigest() != CATALOG_SHA256:
        raise ValueError("Wrong model catalog")
    release = json.loads(raw)
    marker = json.loads((root / ".verified.json").read_text())
    if any((r["model"], r["revision"]) != (MODEL, REVISION) for r in (marker, release)):
        raise ValueError("Wrong Qwen4 model or revision")
    if marker["files"] != sorted(release["files"], key=lambda entry: entry["name"]):
        raise ValueError("Model verification record does not match the staged release")
    for item in marker["files"]:
        path = root / item["name"]
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(root.resolve())
            or path.stat().st_size != item["size"]
        ):
            raise ValueError("Invalid staged model file")
        # The verified staging record covers weight digests. On NFS, stat the
        # shards and re-hash only the much smaller configuration files.
        if path.suffix == ".safetensors":
            continue
        with path.open("rb") as stream:
            digest = (
                hashlib.file_digest(stream, "sha256")
                if sys.version_info >= (3, 11)
                else hashlib.sha256(stream.read())
            )
        if digest.hexdigest() != item["sha256"]:
            raise ValueError("Corrupt staged model file")


def command(root: Path, ampere: bool) -> list[str]:
    cmd = [
        "vllm",
        "serve",
        str(root),
        "--served-model-name",
        MODEL,
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--tensor-parallel-size",
        "1",
        "--max-model-len",
        "4096",
        "--max-num-seqs",
        "32",
        "--gpu-memory-utilization",
        "0.86",
        "--trust-remote-code",
        "--enable-prefix-caching",
        "--enable-prompt-tokens-details",
        "--disable-flashinfer-autotune",
        "--reasoning-parser",
        "qwen4",
        "--tool-call-parser",
        "qwen4",
        "--enable-auto-tool-choice",
        "--language-model-only",
        "--disable-log-requests",
    ]
    if ampere:
        cmd += [
            "--attention-config.indexer_kv_dtype",
            "bf16",
            "--kv-cache-dtype",
            "auto",
            "--gdn-prefill-backend",
            "triton",
        ]
    return cmd


def get(path: str) -> bytes:
    connection = HTTPConnection("127.0.0.1", 8000, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"Local vLLM returned HTTP {response.status}")
        return response.read()
    finally:
        connection.close()


def wait_ready(process: subprocess.Popen, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("vLLM exited during startup")
        try:
            get("/health")
            models = json.loads(get("/v1/models"))["data"]
        except (OSError, HTTPException):
            time.sleep(2)
            continue
        if (
            len(models) != 1
            or models[0]["id"] != MODEL
            or models[0].get("revision", REVISION) != REVISION
        ):
            raise RuntimeError("Unexpected served model or revision")
        return
    raise TimeoutError("Local vLLM readiness timeout")


def stop(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)


# Parse the exact same config using the isolated simulation environment.
_CHECK = """
import json,sys,yaml
from pathlib import Path
from urban_energy.config import resolve_path
from urban_energy.simulation.runner import load_wiring
if sys.version_info < (3,10) or sys.prefix == sys.base_prefix:
    raise RuntimeError("Expected a Python 3.10+ simulation venv")
path = Path(sys.argv[1])
scenario,wiring = load_wiring(path)
policy = wiring['policy']
llm = policy['llm']
if (policy['kind'] != 'decision_only' or llm.get('mode') != 'endpoint'
    or llm.get('profile') != 'qwen4_caas' or not wiring.get('live_smoke')):
    raise ValueError("A live, budgeted, loopback-only decision profile is required")
base = resolve_path(yaml.safe_load(path.read_text()).get('outputs_dir','@root/outputs'),path.parent)
print(json.dumps([str(base / scenario.run_id),scenario.horizon_s]))
"""


def bootstrap(venv: Path, wheelhouse: Path, suite: Path) -> Path:
    """Inherit the image's compiled dependencies, install only the two pinned wheels."""
    if sys.version_info < (3, 10) or venv.exists():
        raise ValueError("Use Python 3.10+ and a fresh venv path")
    digests = json.loads(suite.read_text())["sha256"]
    wheels = sorted(wheelhouse.glob("*.whl"))
    if len(wheels) != 2 or [p.name.split("-")[0] for p in wheels] != ["json_repair", "urban_energy"]:
        raise ValueError("Unexpected wheelhouse")
    for path in wheels:
        if (
            path.is_symlink()
            or not path.name.endswith("-py3-none-any.whl")
            or hashlib.sha256(path.read_bytes()).hexdigest() != digests["wheelhouse/" + path.name]
        ):
            raise ValueError("Wheel hash mismatch")
    subprocess.run(
        [sys.executable, "-I", "-m", "venv", "--without-pip", "--system-site-packages", str(venv)],
        check=True,
        timeout=30,
    )
    python = venv / "bin/python"
    # ensurepip ships a wheel even on images that do not expose pip in the base environment.
    install = """
import importlib.util, pathlib, runpy, sys
if importlib.util.find_spec('pip') is None:
    import ensurepip
    sys.path.insert(0, str(next((pathlib.Path(ensurepip.__file__).parent / '_bundled').glob('pip-*.whl'))))
runpy.run_module('pip', run_name='__main__')
"""
    subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            install,
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--no-index",
            "--no-deps",
            "--no-cache-dir",
            "--no-compile",
            "--ignore-installed",
            "--find-links",
            str(wheelhouse),
            *map(str, wheels),
        ],
        check=True,
        timeout=60,
        env=dict(os.environ, PIP_CONFIG_FILE=os.devnull),
    )
    return python


def supervise(args: argparse.Namespace) -> int:
    os.umask(0o077)
    out = args.output.resolve()
    start = time.monotonic()
    suite = getattr(args, "suite", None)
    if suite:
        suite = suite.resolve()
        module, expected_runs, cap = suite_profile(suite)
        summary_name = f"{module}_summary.json"
        if out.is_relative_to(suite.parent) or (
            getattr(args, "bootstrap_venv", None)
            and args.bootstrap_venv.resolve().is_relative_to(suite.parent)
        ):
            raise ValueError("Results and venv must be outside the immutable payload")
    out.mkdir(parents=True, exist_ok=False)
    config = str((suite or args.config).resolve())
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "src"),
        PYTHONNOUSERSITE="1",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        JAX_PLATFORMS="cpu",
    )
    status = {
        "model": MODEL,
        "revision": REVISION,
        "process_completed": False,
        "provider_valid": False,
        "scientific_acceptance": False,
    }
    server = worker = None
    try:
        if suite:
            if getattr(args, "bootstrap_venv", None):
                args.python = bootstrap(
                    args.bootstrap_venv.resolve(), args.wheelhouse or suite.parent / "wheelhouse", suite
                )
                status["bootstrap_s"] = time.monotonic() - start
            env.pop("PYTHONPATH", None)
            base = [
                str(args.python.absolute()),
                "-I",
                "-m",
                "urban_energy.study." + module,
                "--suite",
                config,
            ]
            check = [*base, "--preflight"]
            worker_cmd = [*base, "--live-loopback", "--output", str(out / "runs")]
        else:
            check = [str(args.python), "-c", _CHECK, config]
            worker_cmd = [
                str(args.python),
                "-m",
                "urban_energy",
                "run",
                "--config",
                config,
                "--mode",
                "live-smoke",
            ]
        verify_model(args.model_dir.resolve(), args.catalog)
        preflight = subprocess.run(
            check,
            env=env,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            timeout=120,
        )
        if suite:
            report = out / "runs" / summary_name
        else:
            run_dir, horizon = json.loads(preflight.stdout)
            report = Path(run_dir) / "status.json"
        if report.exists():
            raise FileExistsError("Refusing to reuse stale simulation outputs")
        with (out / "vllm.log").open("x") as log, (out / "simulation.log").open("x") as sim:
            server = subprocess.Popen(
                command(args.model_dir.resolve(), args.ampere),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1"),
            )
            wait_ready(server, args.start_timeout)
            status["ready_s"] = time.monotonic() - start
            worker = subprocess.Popen(
                worker_cmd,
                cwd=ROOT,
                env=env,
                stdout=sim,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + args.timeout
            if suite:
                deadline = min(deadline, start + cap - 85)
            while worker.poll() is None:
                if server.poll() is not None:
                    status["provider_valid"] = False
                    raise RuntimeError("Local provider exited during simulation")
                if time.monotonic() > deadline:
                    raise TimeoutError("Simulation timeout")
                time.sleep(1)
            status["process_completed"] = worker.returncode == 0
            result = json.loads(report.read_text()) if report.is_file() else {}
            if suite:
                runs = result.get("runs") or []
                status["provider_valid"] = bool(server.poll() is None and result.get("provider_valid"))
                status["scientific_acceptance"] = bool(
                    status["process_completed"]
                    and status["provider_valid"]
                    and len(runs) == expected_runs
                    and (module != "bs2027" or result.get("frozen_prompt_audit", {}).get("completed"))
                    and result.get("scientific_acceptance")
                    and all(r.get("replay_byte_identical") for r in runs)
                )
                if result:
                    (out / summary_name).write_bytes(report.read_bytes())
                return 0 if status["scientific_acceptance"] else 1
            counts = result.get("decision_counts") or {}
            budget = (result.get("live") or {}).get("budget") or {}
            status["provider_valid"] = bool(
                server.poll() is None
                and not counts.get("failed")
                and sum(counts.get(k, 0) for k in ("strict", "repaired", "retried")) > 0
                and "stopped_reason" in budget
                and not budget.get("stopped_reason")
            )
            status["scientific_acceptance"] = bool(
                status["process_completed"]
                and status["provider_valid"]
                and result.get("status") == "completed"
                and result.get("completed_s") == horizon
                and result.get("energy_balance_violations") == 0
                and result.get("first_failure") is None
            )
            return 0 if status["scientific_acceptance"] else 1
    finally:
        try:
            stop(worker)
        finally:
            try:
                stop(server)
            finally:
                status["wall_s"] = time.monotonic() - start
                (out / "supervisor.json").write_text(json.dumps(status, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model-dir", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    scenario = parser.add_mutually_exclusive_group(required=True)
    scenario.add_argument("--config", type=Path)
    scenario.add_argument("--suite", type=Path)
    python = parser.add_mutually_exclusive_group(required=True)
    python.add_argument("--python", type=Path)
    python.add_argument("--bootstrap-venv", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--ampere", action="store_true")
    parser.add_argument("--start-timeout", type=float, default=1200)
    parser.add_argument("--timeout", type=float, default=86400)
    args = parser.parse_args()
    if args.bootstrap_venv and not args.suite:
        parser.error("--bootstrap-venv requires --suite")
    if not args.catalog:
        args.catalog = (
            args.suite.parent if args.suite else ROOT / "outputs/qwen4_rcp_trial"
        ) / "model-files.json"

    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    if args.suite:
        signal.signal(signal.SIGALRM, terminate)
        signal.alarm(suite_profile(args.suite)[2] - 85)
    return supervise(args)


if __name__ == "__main__":
    raise SystemExit(main())
