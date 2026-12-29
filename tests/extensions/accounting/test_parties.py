import pytest

from extensions.accounting import catalog
from extensions.accounting.domain import Book, Commodity, Party
from extensions.accounting.graph import Graph, row_id
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.database
async def test_imported_parties_join_parties_created_by_hand(empty_graph):

  async with graph_uow() as uow:
    graph = Graph(uow)
    base = Commodity(code="CNY")
    book = (
      await catalog.create_book(graph, Book(name="往来", entity="往来", base_currency=base))
    )["id"]
    manual = await catalog.add_party(graph, book, Party(name="手工客户"))
    imported = await graph.add("party", {"guid": "g1", "name": "导入客户"}, book)
    assert await catalog.add_party(graph, book, Party(name="手工客户")) == manual
    reused = await catalog.add_party(graph, book, Party(name="导入客户"))
    assert reused["id"] == row_id(imported)
    assert {row["id"] for row in await catalog.list_parties(graph, book)} == {
      manual["id"],
      row_id(imported),
    }
