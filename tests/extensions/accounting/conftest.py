"""Start each ledger scenario on an empty graph, including reruns by node ID."""

from tests.extensions.accounting.rest import Rest

from extensions.accounting import catalog
from extensions.accounting.domain import Book, Commodity
from extensions.accounting.graph import Graph
from inkcre_core.persistence.info_base.uow import graph_uow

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


@pytest.fixture
async def rest(accounting_api):
  async with graph_uow() as uow:
    graph = Graph(uow)
    form = Book(name="规则", entity="规则", base_currency=Commodity(code="CNY"))
    book = (await catalog.create_book(graph, form))["id"]
    accounts = {}
    for code, category, extra in (
      ("cash", "asset", {"cash": True}),
      ("receivable", "asset", {"open_items": True}),
      ("income", "income", {}),
      ("expense", "expense", {}),
      ("retained", "equity", {}),
    ):
      body = {"code": code, "name": code, "category": category, **extra}
      accounts[code] = (
        await catalog.add_account(graph, book, catalog.Account.model_validate(body))
      )["id"]
  return Rest(accounting_api, book, accounts)
