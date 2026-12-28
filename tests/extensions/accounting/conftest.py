"""Start each ledger scenario on an empty graph, including reruns by node ID."""

import pytest


@pytest.fixture
async def accounting(empty_graph, monkeypatch):
  from tests.extension_program.harness import serve_extension

  async with serve_extension(monkeypatch, "inkcre/accounting") as client:
    yield client


@pytest.fixture
async def accounting_api(empty_graph):
  from extensions.accounting.api import api
  from tests.asgi import router_client

  async with router_client(api, base_url="http://accounting.test") as client:
    yield client
