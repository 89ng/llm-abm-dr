import pytest

from urban_energy.behavior.llm.client import _reset_registry_for_tests


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def reset_quota_registry():
    _reset_registry_for_tests()
    yield
    _reset_registry_for_tests()
