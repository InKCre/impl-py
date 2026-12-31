from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import event

from app.engine import ASYNC_DB_ENGINE
from extensions.accounting.api import api
from extensions.accounting.catalog import create_book
from extensions.accounting.domain import Book, Commodity
from extensions.accounting.graph import Graph, row_id, view
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.database
def test_voucher_pages(async_runner):
  async_runner.run(exercise_pages())


async def exercise_pages():
  async with graph_uow() as uow:
    graph = Graph(uow)
    book = await create_book(
      graph, Book(name="分页", entity="分页", base_currency=Commodity(code="CNY"))
    )
    other = await create_book(
      graph, Book(name="另一本", entity="分页", base_currency=Commodity(code="CNY"))
    )
    headers = [
      {"date": day, "series": series, "number": number, "state": state, "memo": "凭证"}
      for day, series, number, state in (
        ("2026-03-02", "记", 1, "posted"),
        ("2026-03-01", "记", 10, "posted"),
        ("2026-03-01", "记", None, "draft"),
        ("2026-03-01", "记", 2, "posted"),
        ("2026-03-01", "Z", 1, "posted"),
        ("2026-03-01", "记", None, "void"),
        ("2026-02-28", "记", 5, "posted"),
        ("2026-03-01", "a", 1, "posted"),
      )
    ]
    blocks = await graph.add_many("transaction", headers)
    await graph.links([(row_id(block), book["id"], "book") for block in blocks])
    currency = book["base_currency_id"]
    await graph.links([(row_id(block), currency, "currency") for block in blocks])
    # Two identical incoming edges must not duplicate a voucher or change the count.
    await graph.links([(row_id(blocks[0]), book["id"], "book")])
    await graph.add("transaction", headers[0], other["id"])
    docs = [
      dict(
        view(block),
        currency_id=currency,
        debit="0",
        credit="0",
        evidence_count=0,
        party_ids=[],
      )
      for block in blocks
    ]

  app = FastAPI()
  app.include_router(api)
  async with httpx.AsyncClient(
    transport=httpx.ASGITransport(app=app), base_url="http://accounting.test"
  ) as client:

    async def check(indices, total, **params):
      received = []

      def observe(conn, cursor, sql, args, context, executemany):  # noqa: PLR0913
        if cursor.description:
          received.append(cursor.rowcount)

      engine = ASYNC_DB_ENGINE.sync_engine
      event.listen(engine, "after_cursor_execute", observe)
      try:
        response = await client.get(f"/books/{book['id']}/transactions", params=params)
      finally:
        event.remove(engine, "after_cursor_execute", observe)
      assert response.status_code == 200, response.text
      assert response.json() == {"rows": [docs[i] for i in indices], "total": total}
      # Book lookup, count, page and one batch of links for just that page.
      assert 0 < len(received) <= 4, received
      assert sum(received) <= len(indices) * 3 + int(0 in indices) + 2, received

    await check([6, 4, 7, 2, 5, 3, 1, 0], 8)
    await check([2], 8, offset=3, limit=1)
    await check([5, 3], 8, offset=4, limit=2)
    await check([0], 8, offset=7, limit=3)
    await check([], 8, offset=8)
    await check([], 8, offset=10**30)
    await check([0], 1, start="2026-03-02")
    await check([6], 1, end="2026-02-28")
    await check([6, 4, 7, 3, 1, 0], 6, state="posted")
    await check([2], 1, state="draft", end="2026-03-01")
    await check([5], 1, state="void", start="2026-03-01")
    await check([3, 1], 4, start="2026-03-01", end="2026-03-01", state="posted", offset=2)
    await check([], 0, start="2026-03-03")
