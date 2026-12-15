"""Batch control tests never start a regional simulation."""
import json
from pathlib import Path

import pytest

from urban_energy.study import regional_scenarios as runner


def test_plan_and_frozen_hashes(capsys, monkeypatch):
    root = runner.study.OUTPUT
    if not (root / runner.BUNDLE).is_file():
        pytest.skip("Requires frozen Lausanne bundles")
    monkeypatch.setattr(runner, "_run", lambda *_: pytest.fail("dry-run started a simulation"))
    runner.main(["--study-dir", str(root), "--missing-only", "--dry-run"])
    plan = capsys.readouterr().out
    assert len(runner.SCENARIO_ORDER) == 8
    for key, spec in runner.SCENARIO_SPECS.items():
        if key in runner.LEGACY_PAIR:
            assert f"{key} ->" not in plan
        elif not (root / spec.directory).exists():
            assert f"{key} -> {root / spec.directory}" in plan
        args = runner.simulation_args(root, spec)
        assert "--allow-factorized-fallback" in args
        assert ("--weather-summary-json" in args) == ("--weather-label" in args) == (spec.growth == "2pct")
        assert ("--wfh-twins-dir" in args) == (spec.occupancy == "wfh")
        if spec.occupancy == "wfh":
            assert args[args.index("--wfh-target-share") + 1] == "0.65"
        assert args[args.index("--sample-csv") + 1] == str(spec.sample_path(root))
        if spec.growth == "2pct":
            assert "ch2025_puy_gwl2p5" in args[args.index("--epw") + 1]
            assert "ch2025_gwl2p5" in args[args.index("--solar-csv") + 1]
    runner.verify_frozen(root)


def test_exact_six_missing_and_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "verify_frozen", lambda *_: None)
    flags = ["--study-dir", str(tmp_path), "--dry-run", "--missing-only"]
    runner.main(flags)
    plan = capsys.readouterr().out
    assert [line.split()[0] for line in plan.splitlines() if " -> " in line] == [
        "1pct_te_routine", "1pct_te_wfh", "1pct_m1m2m3_wfh",
        "2pct_te_routine", "2pct_te_wfh", "2pct_m1m2m3_routine",
    ]
    runner.main([*flags, "--only", "2pct_te_wfh"])
    assert capsys.readouterr().out.count(" -> ") == 1
    assert not list(tmp_path.iterdir())


def test_redirect_and_hash_guards(tmp_path):
    frozen = tmp_path / "scenario_2pct_wfh"
    frozen.mkdir()
    (tmp_path / runner.SAMPLE).write_bytes(b"incorrect")
    with pytest.raises(ValueError, match="SHA-256"):
        runner.verify_frozen(tmp_path)
    alias = tmp_path / "scenarios"
    alias.symlink_to(frozen)
    for path in (tmp_path, frozen, alias, alias / "future"):
        with pytest.raises(ValueError, match="frozen"):
            runner.check_destination(tmp_path, path)


def test_staging_manifest_resume_and_failure(tmp_path, monkeypatch):
    spec = runner.SCENARIO_SPECS["1pct_m1m2m3_wfh"]
    dest = tmp_path / spec.directory
    settings = dict(scenario_id=spec.id, arguments=[], inputs={"test": "hash"})
    calls = []

    def fake(command, check):
        stage = Path(command[-1])
        assert check and stage != dest and not dest.exists()
        stage.mkdir()
        for name in runner.OUTPUT_FILES:
            (stage / name).write_text(name)
        calls.append(command)

    monkeypatch.setattr(runner, "verify_frozen", lambda *_: None)
    monkeypatch.setattr(runner, "_settings", lambda *_: settings)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **kw: "revision")
    monkeypatch.setattr(runner.subprocess, "run", fake)
    flags = ["--study-dir", str(tmp_path), "--only", spec.id]
    runner.main(flags)
    assert json.loads((dest / runner.MANIFEST).read_text())["code_revision"] == "revision"
    assert runner.verified_run(dest, settings)
    assert not runner.verified_run(dest, dict(settings, inputs={"test": "changed"}))
    runner.main([*flags, "--resume"])
    runner.main([*flags, "--verify-only"])
    assert len(calls) == 1
    (dest / runner.BUNDLE).write_text("damaged")
    with pytest.raises(ValueError, match="stale"):
        runner.main([*flags, "--verify-only"])

    def fail(*args, **kwargs):
        raise RuntimeError("simulation failed")

    monkeypatch.setattr(runner.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="simulation failed"):
        runner.main([*flags, "--resume"])
    assert (dest / runner.BUNDLE).read_text() == "damaged"
