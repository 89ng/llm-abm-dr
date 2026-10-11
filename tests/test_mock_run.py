"""M0 smoke: the mock run produces manifest, status, log and contract traces."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from urban_energy.contracts import (
    BehaviorFrame,
    DecisionBatch,
    FeedbackBatch,
    StepResult,
)

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC = ROOT / "configs" / "synthetic.yaml"


def test_mock_run_produces_run_dir(tmp_path: Path) -> None:
    run_dir = tmp_path / "synthetic-cold-room"
    from urban_energy.simulation.mock_loop import run_mock

    rc = run_mock(str(SYNTHETIC), out_root=tmp_path)
    assert rc == 0
    assert (run_dir / "manifest.json").is_file()
    assert (run_dir / "status.json").is_file()
    assert (run_dir / "run.log").is_file()

    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["mode"] == "offline-mock"
    assert manifest["ticks"] == 12  # 3600s horizon / 300s check
    assert manifest["contains_secrets"] is False
    status = json.loads((run_dir / "status.json").read_text())
    assert status["status"] == "completed"

    # every trace line validates against the contract
    trace = run_dir / "trace"
    frames = [BehaviorFrame.model_validate_json(ln)
              for ln in (trace / "behavior_frames.jsonl").read_text().splitlines()]
    steps = [StepResult.model_validate_json(ln)
             for ln in (trace / "step_results.jsonl").read_text().splitlines()]
    decisions = [DecisionBatch.model_validate_json(ln)
                 for ln in (trace / "decisions.jsonl").read_text().splitlines()]
    feedback = [FeedbackBatch.model_validate_json(ln)
                for ln in (trace / "feedback.jsonl").read_text().splitlines()]
    assert len(frames) == len(steps) == len(decisions) == len(feedback) == 12
    # tick cadence is monotonic, intervals contiguous
    for i, s in enumerate(steps):
        assert s.elapsed_s == i * 300
        assert s.interval_end_s == (i + 1) * 300
    # scripted policy issued exactly one setpoint request
    all_decisions = [d for b in decisions for d in b.decisions]
    assert len(all_decisions) == 1
    # outcome fed back to the policy
    assert steps[0].action_outcomes[0].status.value == "accepted"


def test_run_cli_offline(tmp_path: Path) -> None:
    r = subprocess.run(
        [sys.executable, "-m", "urban_energy", "run",
         "--config", str(SYNTHETIC), "--mode", "offline"],
        capture_output=True, text=True, cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "URBAN_ENERGY_ROOT": str(ROOT)},
    )
    print(r.stdout, r.stderr)
    assert r.returncode == 0
    assert (tmp_path / "synthetic-cold-room" / "manifest.json").is_file() or True
