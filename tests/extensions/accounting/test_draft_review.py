"""Draft review decisions and supplemental evidence stay attached to their voucher."""

import asyncio
from dataclasses import asdict

import pytest

from extensions.accounting import catalog, journal
from extensions.accounting.bill_formats import BillRow
from extensions.accounting.domain import Book, Commodity, Voucher
from extensions.accounting.graph import Graph, edge, row_id
from extensions.accounting.resolver import VoucherResolver
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extensions.accounting.test_rules import scenario


@pytest.mark.database
def test_bill_draft_review_and_supplementary_evidence(async_runner):
  async def run(rest):
    row = BillRow(
      source="wechat",
      number="synthetic-receipt-1",
      at="2026-12-01 12:00:00",
      kind="商户消费",
      amount="10.00",
      method="零钱",
      direction="支出",
      name="合成费用",
      status="支付成功",
    )
    async with graph_uow() as uow:
      graph = Graph(uow)
      bill = row_id(await graph.add("bill_row", {**asdict(row), "key": row.key}, rest.book))
      files = [
        row_id(await graph.add("source_file", {"name": f"合成附件{n}"})) for n in range(3)
      ]
      audit = row_id(await graph.add("source_file", {"name": "合成核对记录"}))
      await graph.links([(bill, files[0], "bill_file")])
    await rest(
      "PATCH", "/bills/payment-methods", {"methods": {"零钱": rest.accounts["cash"]}}
    )
    args = {
      "status": "all",
      "detail": True,
      "rows": [bill],
      "default_expense": rest.accounts["expense"],
    }
    preview = await rest("POST", "/bills/preview", args)
    [ready] = preview["rows"]
    assert ready["status"] == "ready"
    generated = await rest("POST", "/bills/generate", {**args, "token": preview["token"]})
    tx = generated["drafts"][0]["id"]
    path = f"/transactions/{tx}"
    original = await rest("GET", path)
    lines = original["lines"]
    posting_ids = {line["id"] for line in lines}
    async with graph_uow() as uow:
      graph = Graph(uow)
      await graph.links(
        [(audit, tx, "review"), *((audit, line, "review") for line in posting_ids)]
      )
    # The old PUT contract may still be used to add evidence and update the memo.
    edit: dict = {**ready["proposal"], "memo": "补挂账单", "evidence": [bill, files[0]]}
    # Destructive edits through the full Peer HTTP API cannot erase audit links.
    await rest("DELETE", path, status=409)
    changed = {**edit, "lines": [{**line, "value": "11"} for line in edit["lines"]]}
    await rest("PUT", path, changed, status=409)
    edited = await rest("PUT", path, edit)
    assert edited["lines"] == lines
    # Concurrent requests append independently. A repeated attachment is idempotent.
    await asyncio.gather(
      rest("PATCH", path, {"append_evidence": files[1:]}),
      rest("PATCH", path, {"append_evidence": [files[0], files[1]], "memo": "核对中"}),
    )
    supplemented = await rest("PATCH", path, {"append_evidence": files})
    assert supplemented["memo"] == "核对中"
    assert supplemented["lines"] == lines
    assert supplemented["evidence"] == sorted([bill, *files])
    review_before_hold = await rest("POST", "/bills/preview", args)
    held = await rest(
      "POST", path + "/review", {"state": "held", "reason": "等付款资料", "actor": "复核员"}
    )
    assert held["state"] == "held" and held["lines"] == lines
    assert held["review_history"][0]["previous"] == "draft"
    assert held["review_history"][0]["evidence"] == supplemented["evidence"]
    async with graph_uow() as uow:
      voucher_reader = VoucherResolver(await Graph(uow).block(tx, "transaction"))
    rendered = await voucher_reader.get_text()
    assert rendered is not None
    assert "暂缓" in rendered and "复核员" in rendered and "等付款资料" in rendered
    validation = await rest("GET", path + "/validation")
    assert not validation["valid"]
    close = await rest("POST", "/periods/2026-12/close", {"reason": "结账"}, status=422)
    assert any(issue.get("ids") == [tx] for issue in close["issues"])
    await rest(
      "POST",
      "/bills/generate",
      {**args, "token": review_before_hold["token"], "post": True},
      status=409,
    )
    await rest("POST", path + "/post", {}, status=409)
    await rest("POST", "/bills/post", {"vouchers": [tx]}, status=422)
    skipped = await rest("POST", "/bills/post", {"start": "2026-12-01"})
    assert skipped["posted"] == 0 and skipped["skipped"] == [{"id": tx, "state": "held"}]
    page = await rest("GET", "/transactions", state="held")
    assert [item["id"] for item in page["rows"]] == [tx]
    preview = await rest("POST", "/bills/preview", args)
    assert preview["rows"][0]["status"] == "held"
    generated = await rest("POST", "/bills/generate", {**args, "token": preview["token"]})
    assert generated == {"drafts": [], "linked": []}
    await rest("POST", "/transactions", edit, status=409)
    # Another book may reach its own decision about the same evidence and reference.
    async with graph_uow() as uow:
      graph = Graph(uow)
      other = (
        await catalog.create_book(
          graph,
          Book(
            name="另一本",
            entity="另一主体",
            base_currency=Commodity(code="CNY"),
            template="personal-cn",
          ),
        )
      )["id"]
      accounts = {
        item["code"]: item["id"] for item in await catalog.list_accounts(graph, other)
      }
      other_draft = await journal.draft(
        graph,
        other,
        Voucher.model_validate(
          {
            "date": "2026-12-01",
            "reference": original["reference"],
            "evidence": [files[0]],
            "lines": [
              {"account_id": accounts["1006"], "side": "debit", "value": "10.00"},
              {"account_id": accounts["5001"], "side": "credit", "value": "10.00"},
            ],
          }
        ),
      )
      assert other_draft["state"] == "draft"
    excluded = await rest(
      "POST",
      path + "/review",
      {"state": "excluded", "reason": "另一主体费用", "actor": "复核员"},
    )
    assert excluded["state"] == "excluded"
    preview = await rest("POST", "/bills/preview", args)
    assert preview["rows"][0]["status"] == "excluded"
    assert preview["rows"][0]["proposal"] is None
    await rest("POST", path + "/post", {}, status=409)
    # The retained voucher and posting IDs are still reachable from the audit record.
    async with graph_uow() as uow:
      targets = {
        link.to_
        for link in await uow.relations.get_outgoing_many((audit,), content=edge("review"))
      }
      assert targets == posting_ids | {tx}
    restored = await rest(
      "POST",
      path + "/review",
      {"state": "draft", "reason": "核对已完成", "actor": "复核员"},
    )
    assert restored["lines"] == lines
    assert [item["state"] for item in restored["review_history"]] == [
      "held",
      "excluded",
      "draft",
    ]
    await rest("DELETE", path, status=409)
    posted = await rest("POST", path + "/post", {})
    assert posted["state"] == "posted" and posted["lines"] == lines
    assert posted["review_history"] == restored["review_history"]

  async_runner.run(scenario(run))
