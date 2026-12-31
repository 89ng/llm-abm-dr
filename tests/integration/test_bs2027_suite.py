"""BS 2027 scientific invariants, offline guardrails, and paired estimands."""

import asyncio
import json
from collections import Counter
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from scripts import run_caas_qwen4_closed_loop as supervisor
from scripts.package_bs2027 import audit_archive
from urban_energy.behavior.llm.client import LLMClient, scientific_temperature
from urban_energy.behavior.llm.decision_only import DecisionOnlyResidentPolicy
from urban_energy.behavior.llm.provider import ProviderFactory
from urban_energy.study import bs2027 as bs
from urban_energy.study import bs2027_audit as audit
from urban_energy.study import bs2027_metrics as metrics
from urban_energy.study import gate4
from urban_energy.study.gate4_metrics import write_json

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "outputs/bs2027_suite"


def test_matrix_and_sensitivity_pairing():
    runs = bs.experiments()
    assert Counter(r["variant"] for r in runs) == {
        "AS1": 12,
        "AS1_Mminus": 6,
        "AS1_T03": 12,
        "AS1_Gold": 2,
    }
    index = {r["run_id"]: r for r in runs}
    assert len(index) == 32
    for r in runs:
        base = index[r["matched_llm_B"]]
        assert r["group"] == base["group"] and base["intervention"] == {"arm": "B", "days": 0}
        assert base["warmup"] == r["warmup"] and r["seed"] == base["seed"]
        assert r["matched_cpu_B"] == bs.group_id(r["seed"], r["room_feedback_alpha"]) + "/B"
        expected = "AS1" if r["variant"] == "AS1_Mminus" else r["variant"]
        assert base["variant"] == expected
        if r["intervention"]["arm"] == "V":
            assert r["intervention"]["days"] == 7
        assert r["policy"]["memory_enabled"] == (r["variant"] != "AS1_Mminus")
        assert r["policy"]["llm"]["temperature"] == (0.3 if r["variant"] == "AS1_T03" else 0)
        if r["variant"] == "AS1_Gold":
            assert r["seed"] == 202701 and r["room_feedback_alpha"] == 0.25
            assert r["policy"]["persona"]["path"] == bs.GOLD


def test_verified_references_and_frozen_memory():
    manifest, cohort = bs.validate_suite(SUITE / "suite.json")
    assert len(manifest["references"]) == 6
    assert Counter(p["stratum"] for p in cohort[:16]) == dict.fromkeys(bs.STRATA, 4)
    assert Counter(p["stratum"] for p in cohort[16:]) == dict.fromkeys(bs.STRATA, 12)
    prompts = json.loads((SUITE / bs.PROMPTS).read_text())
    assert len(prompts) == 200 and sum(r["previous_episode"] is not None for r in prompts) == 100
    assert sum(len(r["allowed"]) == 1 for r in prompts) == 100
    for name, references in manifest["references"].items():
        for label, path in references.items():
            episodes = [
                json.loads(x) for x in (SUITE / path / "episodes.jsonl").read_text().splitlines()
            ]
            assert len(episodes) == 64 * 9 and name in path
            offers = Counter(r["evening"] for r in episodes if r["offered_delta_K"] is not None)
            assert offers == ({} if label == "B" else {f"2025-01-{d}": 32 for d in range(15, 22)})
        with np.load(SUITE / name / "B/paths.npz", allow_pickle=False) as z:
            arr = z["evening_" + cohort[0]["household_id"]]
            assert arr.shape == (9 * 6 * 12, 8) and np.isfinite(arr).all()
    prompts[0]["response_format"]["json_schema"]["strict"] = False
    with pytest.raises(ValueError, match="Invalid frozen"):
        audit.validate_prompts(prompts, cohort, SUITE)
    archive = ROOT / "outputs/bs2027_release/bs2027.tar.gz"
    if archive.exists():
        audit_archive(archive)


def test_reliability_counts_missing_votes_and_keeps_units_separate():
    rows = [
        {"prompt_id": "a", "seed": seed, "action": action, "requested_value": value, "status": status}
        for seed, (action, value, status) in zip(
            audit.REPEATS,
            [
                ("accept_dr", 1, "strict"),
                ("accept_dr", 1.5, "strict"),
                ("accept_dr", 2, "repaired"),
                ("request_local_setpoint", 21, "strict"),
                (None, None, "failed"),
            ],
            strict=True,
        )
    ]
    stats = audit.reliability(rows)
    assert stats["modal_action_agreement_rate"] == 0.6
    assert stats["strict_json_pass_rate"] == 0.6
    spread = stats["requested_value_spread"]
    assert spread["accept_dr"]["mean_range"] == 1
    assert spread["request_local_setpoint"]["mean_range"] is None
    with pytest.raises(ValueError, match="repeat seeds"):
        audit.reliability(rows[:-1])


def test_temperature_and_authorization_isolated(tmp_path):
    with pytest.raises(ValueError, match="temperature"):
        DecisionOnlyResidentPolicy(Mock(spec=LLMClient), temperature=0.7)
    with pytest.raises(ValueError):
        scientific_temperature(0.7)
    assert scientific_temperature(0.7, frozen_audit=True) == 0.7
    with pytest.raises(ValueError):
        scientific_temperature(0.8, frozen_audit=True)
    with pytest.raises(ValueError, match="authorization"):
        ProviderFactory.create({"mode": "endpoint"}, None, frozen_audit=True)
    for profile, attempts in (("qwen4_aiaas", 1), ("qwen4_caas", 3)):
        with pytest.raises(ValueError, match="single-attempt"):
            ProviderFactory.create(
                {"mode": "endpoint", "profile": profile, "max_attempts": attempts},
                {"authorized": True},
                frozen_audit=True,
            )
    with pytest.raises(ValueError, match="authorization"):
        asyncio.run(bs.execute(SUITE / "suite.json", tmp_path / "run"))
    with pytest.raises(ValueError, match="authorized"):
        asyncio.run(audit.run_audit([{}] * 200, tmp_path / "audit", authorized=False))
    assert not list(tmp_path.iterdir())


def test_supervisor_schema_and_caps(tmp_path):
    assert supervisor.suite_profile(SUITE / "suite.json") == ("bs2027", 32, 7200)
    assert supervisor.suite_profile(ROOT / "outputs/gate4_suite/suite.json") == ("gate4", 6, 3600)
    for schema, time in (("unknown", 7200), ("bs2027.v1", 7201), ("gate4.v1", 7200)):
        write_json(tmp_path / "suite.json", {"schema": schema, "wall_cap_s": time})
        with pytest.raises(ValueError):
            supervisor.suite_profile(tmp_path / "suite.json")


def test_independent_replay_fails_on_one_changed_byte(tmp_path, monkeypatch):
    entry = bs.experiments()[0]

    async def altered(root, output, item, *, replay, **kwargs):
        folder = output / item["run_id"]
        path = (folder / "replay" if replay else folder) / "trace"
        path.mkdir(parents=True)
        (path / "canonical_outputs.jsonl").write_bytes(b"1" if replay else b"0")
        return {}, 0.1

    monkeypatch.setattr(gate4, "_simulate", altered)
    with pytest.raises(ValueError, match="replay diverged"):
        asyncio.run(bs.simulate_pair(SUITE, tmp_path, entry))


def test_effects_are_seed_matched_and_use_both_baselines(monkeypatch):
    def stats(value):
        sample = {"campaign": {"F_kWh": value}}
        return {**sample, "strata": dict.fromkeys(bs.STRATA, sample)}

    monkeypatch.setattr(metrics, "paired_tost", lambda *a, **k: {})
    refs = {}
    runs = []
    for entry in bs.experiments():
        if entry["intervention"]["arm"] == "B":
            continue
        alpha = entry["room_feedback_alpha"]
        full = bs.group_id(entry["seed"], alpha)
        refs[full + "/P1"] = stats(1)
        refs[full + "/P1plus"] = stats(1.5)
        value = (4 if alpha == 0.25 else 2) - int(entry["variant"] == "AS1_Mminus")
        runs.append(
            dict(
                entry,
                arm="V",
                within_policy=stats(value),
                common_cpu_B=stats(value * 2),
                dev_16={"within_policy": stats(value), "common_cpu_B": stats(value * 2)},
            )
        )
    results = metrics.contrasts(runs, refs, [], [])["policy_controller"]
    assert results["within_policy"]["all"]["seed_mean"]["I"] == 2
    assert results["common_cpu_B"]["HP_Individual"]["seed_mean"]["I"] == 4
    c = results["within_policy"]["all"]["seed_mean"]["controllers"]["0.25"]
    assert c["M_alpha"] == 1 and c["AS1_minus_P1plus"] == 2.5
