"""Full packaged HTTP integration. Set BS2027_MOCK_OUTPUT to a fresh scratch path."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from concurrent.futures import Future, ProcessPoolExecutor
from pathlib import Path

import pytest

from urban_energy.study import bs2027 as bs

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "outputs/bs2027_suite"
ARCHIVE = ROOT / "outputs/bs2027_release/bs2027.tar.gz"
_SINGLE = bs.simulate_pair


def _pair(entry, root, out):
    return asyncio.run(_SINGLE(root, out, entry))


def _worker():
    # Accelerate only the fixture. All 32 real physics+replay pairs run from the
    # installed wheel, with the normal ordered reducer and the full repeat audit.
    tasks: dict[str, Future] = {}
    with ProcessPoolExecutor(max_workers=10) as pool:

        async def parallel(root, out, entry):
            if not tasks:
                for job in bs.experiments():
                    tasks[job["run_id"]] = pool.submit(_pair, job, root, out)
            return await asyncio.wrap_future(tasks[entry["run_id"]])

        bs.simulate_pair = parallel
        return bs.main()


@pytest.mark.skipif(not os.getenv("BS2027_MOCK_OUTPUT"), reason="full 32-run CPU replay matrix")
def test_all_physical_pairs(tmp_path):
    from scripts import run_caas_qwen4_closed_loop as supervisor
    from scripts.package_bs2027 import audit_archive

    out = Path(os.environ["BS2027_MOCK_OUTPUT"]).resolve()
    suite = tmp_path / "sealed"
    if ARCHIVE.is_file():
        audit_archive(ARCHIVE)
        shutil.unpack_archive(ARCHIVE, suite, filter="data")
        assert (SUITE / "suite.json").read_bytes() == (suite / "suite.json").read_bytes()
    else:
        shutil.copytree(SUITE, suite)
    py = supervisor.bootstrap(tmp_path / "python", suite / "wheelhouse", suite / "suite.json")
    site = next((py.parents[1] / "lib").glob("python*/site-packages"))
    (site / "base.pth").write_text(sysconfig.get_path("purelib") + "\n")
    provider = Path(__file__).with_name("gate4_mock_provider.py").resolve()
    tally = tmp_path / "calls"
    harness = """
import importlib.util, sys
from pathlib import Path
script, provider, tally, fixture = sys.argv[1:5]
spec = importlib.util.spec_from_file_location('caas', script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.verify_model = lambda *args: None
def command(root, ampere):
    assert ampere
    Path(tally+'.boot').open('x').close()
    return [sys.executable, '-IB', provider, tally, '--bs2027']
mod.command = command
original = mod.subprocess.Popen
def start(cmd, **kwargs):
    if '--live-loopback' in cmd:
        assert cmd[1:4] == ['-I', '-m', 'urban_energy.study.bs2027']
        cmd = [cmd[0], '-IB', fixture, *cmd[4:]]
    return original(cmd, **kwargs)
mod.subprocess.Popen = start
sys.argv = [script, *sys.argv[5:]]
raise SystemExit(mod.main())
"""
    process = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            harness,
            str(suite / "scripts/run_caas_qwen4_closed_loop.py"),
            str(provider),
            str(tally),
            str(Path(__file__).resolve()),
            "--ampere",
            "--suite",
            str(suite / "suite.json"),
            "--python",
            str(py),
            "--model-dir",
            str(tmp_path),
            "--output",
            str(out),
            "--start-timeout",
            "30",
            "--timeout",
            "1800",
        ],
        cwd=tmp_path,
        env={**os.environ, "TIKTOKEN_CACHE_DIR": str(tmp_path / "offline")},
        text=True,
        capture_output=True,
        timeout=1920,
        check=False,
    )
    log = out / "simulation.log"
    assert process.returncode == 0, process.stderr[-500:] + (
        log.read_text()[-700:] if log.exists() else ""
    )
    result = json.loads((out / "bs2027_summary.json").read_text())
    status = json.loads((out / "supervisor.json").read_text())
    assert all(status[key] for key in ("process_completed", "provider_valid", "scientific_acceptance"))
    assert result["scientific_acceptance"] and result["replay_byte_identical"] and not result["errors"]
    assert len(result["runs"]) == 32 and len(result["references"]) == 18
    assert result["aggregate"]["episodes"] == 12384
    assert result["gold_vs_kimi"]["clusters"] == 16
    for run in result["runs"]:
        folder = out / "runs" / run["run_id"]
        canon = "trace/canonical_outputs.jsonl"
        assert (folder / canon).read_bytes() == (folder / "replay" / canon).read_bytes()
        assert not (folder / "replay/llm_calls.jsonl").exists()
        for key in ("within_policy", "common_cpu_B"):
            stats = run[key]
            assert len(stats["dwellings"]) == run["households"] and len(stats["strata"]) == 4
            assert len(stats["days"]) == 9 and stats["recovery"]["offers"] == 0
            assert all(d["episode_completeness"] == 1 for d in stats["days"])
            assert stats["campaign"]["Top_C19_Kh_mean"] >= 0
    audit = result["frozen_prompt_audit"]
    assert audit["completed"] and audit["budget"]["attempts"] == 3000
    for t in ("0.0", "0.3", "0.7"):
        block = audit["temperatures"][t]
        assert block["calls"] == 1000 and block["strict_json_pass_rate"] == 1
        assert block["modal_action_agreement_rate"] == 1
    logs = tally.read_text().splitlines()
    assert len(logs) == result["aggregate"]["calls"] + 3000
    assert sum(row.split()[1] == "0.7" for row in logs) == 1000
    assert {int(row.split()[0]) for row in logs[-3000:]} == set(range(202701, 202706))


if __name__ == "__main__":
    raise SystemExit(_worker())
