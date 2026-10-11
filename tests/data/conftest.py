from __future__ import annotations

from pathlib import Path

import pytest

SYNTH = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "synthetic"
RAW = Path(__file__).resolve().parents[2] / "data" / "local" / "raw"


@pytest.fixture(scope="session")
def synth() -> Path:
    return SYNTH


@pytest.fixture(scope="session")
def raw() -> Path:
    return RAW


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "local_only: requires restricted raw data (skipped in CI)")
