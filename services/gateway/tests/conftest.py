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


@pytest.fixture
def dynamo_table(monkeypatch):
    """The gateway's single table in moto (in-process DynamoDB)."""
    from moto import mock_aws

    for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                       "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        from app.dynamo import DynamoTable, create_table, make_client

        client = make_client("us-east-1")
        create_table(client, "inferno-test")
        yield DynamoTable(client, "inferno-test")
