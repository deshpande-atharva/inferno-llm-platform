"""Fixtures for the gateway tests.

pytest runs with --import-mode=importlib, which does not put services/gateway
(or this folder) on sys.path, so both are added here. Each test gets a FRESH
import of the gateway with its own environment (load_gateway in _gw.py), so
SPEC values read at import time can differ per test. llama-server is mocked
with respx at http://inference.test.
"""

import sys
from pathlib import Path

import pytest
import respx

HERE = Path(__file__).resolve().parent
for path in (HERE.parent, HERE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from _gw import load_gateway, running  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gateway(monkeypatch):
    """gateway(**env) -> async context manager yielding an httpx client."""

    def start(**env: str):
        return running(load_gateway(monkeypatch, **env))

    return start


@pytest.fixture
def upstream():
    with respx.mock(assert_all_called=False) as router:
        yield router
