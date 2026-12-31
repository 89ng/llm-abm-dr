"""Offline supervisor tests with fake processes and a fake health response."""

import hashlib
import json
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import run_caas_qwen4_closed_loop as caas


def test_exact_model_and_ampere_options(tmp_path, monkeypatch):
    cmd = caas.command(tmp_path, True)
    assert cmd[:2] == ["vllm", "serve"]
    for key, value in [
        ("--host", "127.0.0.1"),
        ("--port", "8000"),
        ("--served-model-name", caas.MODEL),
        ("--attention-config.indexer_kv_dtype", "bf16"),
        ("--gdn-prefill-backend", "triton"),
    ]:
        assert cmd[cmd.index(key) + 1] == value
    fake = Mock()
    fake.poll.return_value = None
    responses = {"/health": b"ok", "/v1/models": b'{"data":[{"id":"wrong"}]}'}
    monkeypatch.setattr(caas, "get", responses.__getitem__)
    with pytest.raises(RuntimeError, match="Unexpected"):
        caas.wait_ready(fake, 1)
    responses["/v1/models"] = json.dumps({"data": [{"id": caas.MODEL, "revision": "bad"}]}).encode()
    with pytest.raises(RuntimeError, match="Unexpected"):
        caas.wait_ready(fake, 1)
    responses["/v1/models"] = json.dumps({"data": [{"id": caas.MODEL}]}).encode()
    caas.wait_ready(fake, 1)


def test_staged_model_checks_marker_sizes_and_only_hashes_configs(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    weights = tmp_path / "part.safetensors"
    config.write_bytes(b"{}")
    weights.write_bytes(b"weights")
    files = [
        {"name": p.name, "size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in (config, weights)
    ]
    release = {"model": caas.MODEL, "revision": caas.REVISION, "files": files}
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(release))
    marker = tmp_path / ".verified.json"
    marker.write_bytes(catalog.read_bytes())
    monkeypatch.setattr(caas, "CATALOG_SHA256", hashlib.sha256(catalog.read_bytes()).hexdigest())
    digest = Mock(wraps=hashlib.file_digest)
    monkeypatch.setattr(caas.hashlib, "file_digest", digest)
    caas.verify_model(tmp_path, catalog)
    assert [call.args[0].name for call in digest.call_args_list] == [str(config)]
    config.write_bytes(b"[]")
    with pytest.raises(ValueError, match="Corrupt"):
        caas.verify_model(tmp_path, catalog)
    config.write_bytes(b"{}")
    weights.write_bytes(b"short")
    with pytest.raises(ValueError, match="Invalid staged"):
        caas.verify_model(tmp_path, catalog)
    marker.write_text(json.dumps(dict(release, files=[])))
    with pytest.raises(ValueError, match="verification record"):
        caas.verify_model(tmp_path, catalog)


@pytest.mark.parametrize(
    "failure", ["health", "invalid_decision", "energy", "no_live", "no_report", None]
)
def test_shutdown_and_separate_acceptance_status(tmp_path, monkeypatch, failure):
    server, worker = Mock(), Mock()
    server.poll.return_value = None
    worker.poll.return_value = worker.returncode = 0
    args = Namespace(
        model_dir=tmp_path,
        catalog=tmp_path / "catalog.json",
        config=tmp_path / "run.yaml",
        ampere=True,
        python=tmp_path / "python",
        output=tmp_path / "out",
        timeout=5,
        start_timeout=5,
    )
    monkeypatch.setattr(caas.os, "umask", Mock())
    monkeypatch.setattr(caas, "verify_model", Mock())
    monkeypatch.setattr(
        caas, "wait_ready", Mock(side_effect=RuntimeError if failure == "health" else None)
    )
    monkeypatch.setattr(
        caas.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(stdout=json.dumps([str(tmp_path), 3600]))),
    )
    shutdown = Mock()
    monkeypatch.setattr(caas, "stop", shutdown)

    def start(cmd, **kwargs):
        if cmd[0] == "vllm":
            return server
        assert cmd[0] == str(args.python) and cmd[-1] == "live-smoke"
        if failure in ("no_live", "no_report"):
            worker.poll.return_value = worker.returncode = 1
            if failure == "no_live":
                (tmp_path / "status.json").write_text(
                    json.dumps({"status": "failed", "decision_counts": {"strict": 1}})
                )
            return worker
        (tmp_path / "status.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "completed_s": 3600,
                    "energy_balance_violations": int(failure == "energy"),
                    "first_failure": None,
                    "decision_counts": {"strict": 3, "failed": int(failure == "invalid_decision")},
                    "live": {"budget": {"stopped_reason": None}},
                }
            )
        )
        return worker

    monkeypatch.setattr(caas.subprocess, "Popen", start)
    if failure == "health":
        with pytest.raises(RuntimeError):
            caas.supervise(args)
    else:
        assert caas.supervise(args) == int(failure is not None)
    status = json.loads((args.output / "supervisor.json").read_text())
    assert status["process_completed"] == (failure not in ("health", "no_live", "no_report"))
    assert status["provider_valid"] == (failure in ("energy", None))
    assert status["scientific_acceptance"] == (failure is None)
    shutdown.assert_any_call(server)
