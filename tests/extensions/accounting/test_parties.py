from types import SimpleNamespace
from typing import Any, cast

import pytest

from extensions.accounting import catalog, gnucash
from extensions.accounting.domain import Book, Commodity, Party
from extensions.accounting.graph import Graph
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.database
def test_imported_parties_join_parties_created_by_hand(async_runner):
  async def scenario():
    async with graph_uow() as uow:
      graph = Graph(uow)
      base = Commodity(code="CNY")
      book = (
        await catalog.create_book(
          graph, Book(name="往来", entity="往来", base_currency=base)
        )
      )["id"]
      manual = await catalog.add_party(graph, book, Party(name="手工客户"))
      parsed = cast(
        Any, SimpleNamespace(parties={"g1": {"guid": "g1", "name": "导入客户"}})
      )
      imported = await gnucash.import_parties(graph, book, parsed)
      assert await gnucash.import_parties(graph, book, parsed) == imported
      assert (await catalog.add_party(graph, book, Party(name="手工客户"))) == manual
      reused = await catalog.add_party(graph, book, Party(name="导入客户"))
      assert reused["id"] == imported["g1"]
      assert {row["id"] for row in await catalog.list_parties(graph, book)} == {
        manual["id"],
        imported["g1"],
      }

  async_runner.run(scenario())
