"""A scoped PAT can use a granted book without acquiring general Block access."""

from mcp.shared.exceptions import MCPError
import pytest

from extensions.accounting import catalog, journal
from extensions.accounting.domain import Book, Commodity, Party, Voucher
from extensions.accounting.graph import Graph, row_id
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extension_program.harness import ACTION, QUERY, serve_extension


async def seed(graph: Graph, name: str):
  book = (
    await catalog.create_book(
      graph,
      Book(
        name=name,
        entity=name,
        base_currency=Commodity(code="CNY"),
        template="small-enterprise-cn",
      ),
    )
  )["id"]
  party = (await catalog.add_party(graph, book, Party(name=name)))["id"]
  evidence = row_id(await graph.add("source_file", {"note": name}, book))
  chart = {item["code"]: item["id"] for item in await catalog.list_accounts(graph, book)}
  definition = next(
    item["id"]
    for item in await catalog.definitions(graph, book)
    if item["kind"] == "balance-sheet"
  )
  body = {
    "date": "2026-12-10",
    "memo": name,
    "evidence": [evidence],
    "lines": [
      {
        "account_id": chart["1122"],
        "side": "debit",
        "value": "21",
        "dimensions": {"party": party},
      },
      {"account_id": chart["5001"], "side": "credit", "value": "21"},
    ],
  }
  voucher = await journal.draft(graph, book, Voucher.model_validate(body))
  return book, definition, voucher["id"], body


@pytest.mark.database
def test_book_scope_on_mcp_wire(async_runner, monkeypatch):
  async def journey():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book, definition, tx, body = await seed(graph, "个人")
      other, foreign_definition, foreign_tx, foreign = await seed(graph, "公司专属资料")
      # A Peer may have recorded unscoped evidence before this PAT was issued.
      legacy = Voucher.model_validate({**body, "evidence": foreign["evidence"]})
      existing = await journal.draft(graph, book, legacy)
      recorded = await journal.draft(graph, book, legacy)
      await journal.post(graph, book, recorded["id"], None)
      standalone = row_id(await graph.add("source_file", {"note": "未分配的原件"}))
      foreign_currency = (await catalog.get_book(graph, other))["base_currency_id"]
      foreign_line = (await journal.transaction(graph, other, foreign_tx))["lines"][0]["id"]

    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      query, action = mcp.query, mcp.action
      assert set(await mcp.tools()) == {QUERY, ACTION}
      assert (await mcp.client.list_resources()).resources == []
      assert (await mcp.client.list_resource_templates()).resource_templates == []
      with pytest.raises(MCPError):
        await mcp.client.read_resource(
          f"inkcre://blocks/{foreign_tx}/content/raw/text/root"
        )
      for name, arguments in [
        ("read_blocks", {"blocks": [foreign_tx]}),
        ("open_entities", {"entities": [f"block:{foreign_tx}"]}),
        ("expand_entities", {"entities": [f"block:{foreign_tx}"]}),
        ("query", {"query": "公司", "features": ["lexical"]}),
        ("run_retrieval_program", {"script": "1"}),
      ]:
        result = await mcp.client.call_tool(name, arguments)
        assert result.is_error and "公司专属资料" not in str(result)

      assert [item["id"] for item in await query("accounting_books()")] == [book]
      args = {"book": book, "tx": tx}
      check = await query(
        f"accounting_validate_drafts({{'book': {book}, 'transactions': [{tx}]}})"
      )
      assert check[0]["id"] == tx and check[0]["valid"] and not check[0]["warnings"]
      summary = await query(f"accounting_vouchers({{'book': {book}}})")
      row = next(r for r in summary["rows"] if r["id"] == tx)
      assert row["party_ids"] == [body["lines"][0]["dimensions"]["party"]]
      assert row["debit"] == row["credit"] == "21" and row["evidence_count"] == 1
      visible = await query(f"accounting_voucher({args!r})")
      assert visible["evidence"] == body["evidence"]
      assert visible["lines"][0]["dimensions"] == body["lines"][0]["dimensions"]
      assert (await action(f"accounting_post({args!r})", error=True))[
        "kind"
      ] == "permission_denied"

      foreign_account = foreign["lines"][0]["account_id"]
      for expression in (
        f"accounting_accounts({{'book': {other}}})",
        f"accounting_bill_preview({{'book': {other}}})",
        f"accounting_detail_ledger({{'book': {book}, 'account': {foreign_account}}})",
      ):
        result = await query(expression, error=True)
        assert result["kind"] == "function_error" and "公司专属资料" not in str(result)

      async def inaccessible(identity):
        return await query(
          f"accounting_voucher({{'book': {book}, 'tx': {identity}}})", error=True
        )

      assert await inaccessible(foreign_tx) == await inaccessible(2147483647)
      report = {
        "book": book,
        "definition": definition,
        "period": "2026-12",
        "format": "csv",
      }
      assert (await query(f"accounting_export({report!r})"))["url"]
      for switched in (
        {"book": other, "definition": foreign_definition},
        {"definition": foreign_definition},
      ):
        await query(f"accounting_export({report | switched!r})", error=True)

      mcp.grant(write=True)
      guide = await query('help("accounting")')
      assert "accounting_bill_import" not in guide
      assert "accounting_create_personal_book" not in guide
      assert "accounting_create_draft" in guide
      for expression in (
        f"accounting_bill_import({{'book': {book}, 'file': {foreign['evidence'][0]}}})",
        "accounting_create_personal_book({'name':'公司专属资料'})",
        "core_extract_zip({'file': 1})",
      ):
        assert (
          "unavailable to this program" in (await action(expression, error=True))["message"]
        )

      party = foreign["lines"][0]["dimensions"]["party"]
      for changed in (
        {"evidence": foreign["evidence"]},
        {"evidence": [standalone]},
        {"currency_id": foreign_currency},
        {"lines": [{**body["lines"][0], "account_id": foreign_account}, body["lines"][1]]},
        *(
          {"lines": [{**body["lines"][0], "dimensions": {key: party}}, body["lines"][1]]}
          for key in ("party", "project")
        ),
      ):
        entry = {"book": book, "voucher": body | changed}
        assert (await action(f"accounting_create_draft({entry!r})", error=True))[
          "kind"
        ] == "function_error"
      await action(
        f"accounting_post({{'book': {book}, 'tx': {existing['id']}}})", error=True
      )
      reverse = {
        "book": book,
        "tx": recorded["id"],
        "body": {"date": "2026-12-11", "reason": "冲销旧账"},
      }
      assert (
        "not found in this book"
        in (await action(f"accounting_reverse({reverse!r})", error=True))["message"]
      )
      settlement = {
        "book": book,
        "body": {
          "source_id": recorded["lines"][0]["id"],
          "target_id": foreign_line,
          "amount": "1",
        },
      }
      assert (
        "not found in this book"
        in (await action(f"accounting_settle({settlement!r})", error=True))["message"]
      )
      await action(
        f"accounting_delete_draft({{'book': {book}, 'tx': {foreign_tx}}})", error=True
      )
      entry = {"book": book, "voucher": body}
      before = await query(f"accounting_vouchers({{'book': {book}}})")
      rejected = await action(
        f"accounting_create_draft({entry!r})\n"
        f"accounting_post({{'book': {other}, 'tx': {foreign_tx}}})",
        error=True,
      )
      assert rejected["line"] == 2
      assert await query(f"accounting_vouchers({{'book': {book}}})") == before
      posted = await action(
        f"v = accounting_create_draft({entry!r})\n"
        f"accounting_post({{'book': {book}, 'tx': v['id']}})"
      )
      assert posted["state"] == "posted" and posted["evidence"] == body["evidence"]

      # Access to both books does not permit mixing their references.
      mcp.sink.update_config({**mcp.sink.config.model_dump(), "blocks": [book, other]})
      assert {item["id"] for item in await query("accounting_books()")} == {book, other}
      edit = {**args, "voucher": {**body, "evidence": foreign["evidence"]}}
      await action(f"accounting_edit_draft({edit!r})", error=True)
      assert await query(f"accounting_voucher({args!r})") == visible

      # A live edit changes the list and enforcement on the same MCP connection.
      mcp.sink.update_config({**mcp.sink.config.model_dump(), "blocks": [other]})
      assert [item["id"] for item in await query("accounting_books()")] == [other]
      assert (await query(f"accounting_voucher({{'book': {other}, 'tx': {foreign_tx}}})"))[
        "state"
      ] == "draft"
      await query(f"accounting_voucher({args!r})", error=True)

  async_runner.run(journey())


@pytest.mark.database
def test_scoped_draft_changes_preserve_incoming_references(async_runner, monkeypatch):
  async def journey():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book, _, referenced_tx, body = await seed(graph, "个人")
      party = body["lines"][0].pop("dimensions")["party"]
      await journal.draft(graph, book, Voucher.model_validate(body), referenced_tx)
      other, _, _, foreign = await seed(graph, "公司专属资料")
      line_owner = await journal.draft(graph, book, Voucher.model_validate(body))
      free = await journal.draft(graph, book, Voucher.model_validate(body))
      # A full Peer can link arbitrary evidence and dimension targets. Only one
      # of these two drafts is referenced directly; the other via its posting.
      foreign["evidence"] = [referenced_tx]
      foreign["lines"][1]["dimensions"] = {"project": line_owner["lines"][0]["id"]}
      linked = await journal.draft(graph, other, Voucher.model_validate(foreign))
      before = await journal.transaction(graph, other, linked["id"])

    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      mcp.grant(write=True)
      replacement = {**body, "memo": "修改个人凭证"}
      for tx in (referenced_tx, line_owner["id"]):
        key = {"book": book, "tx": tx}
        before_edit = await mcp.query(f"accounting_voucher({key!r})")
        edit = {**key, "voucher": replacement}
        updated = await mcp.action(f"accounting_edit_draft({edit!r})")
        assert updated["memo"] == replacement["memo"]
        assert updated["lines"] == before_edit["lines"]
        changed_other = {
          **replacement,
          "lines": [
            replacement["lines"][0],
            {**replacement["lines"][1], "memo": "补充行摘要"},
          ],
        }
        result = await mcp.action(
          f"accounting_edit_draft({{**{key!r}, 'voucher': {changed_other!r}}})"
        )
        assert result["id"] == tx
        assert result["lines"][0] == before_edit["lines"][0]
        assert result["lines"][1]["id"] != before_edit["lines"][1]["id"]
        assert result["lines"][1]["memo"] == "补充行摘要"
        changed = {
          **changed_other,
          "lines": [
            {
              **changed_other["lines"][0],
              "memo": "已归户",
              "dimensions": {"party": party},
            },
            changed_other["lines"][1],
          ],
        }
        script = f"accounting_edit_draft({{**{key!r}, 'voucher': {changed!r}}})"
        if tx == referenced_tx:
          enriched = await mcp.action(script)
          assert enriched["id"] == tx
          assert enriched["lines"][0]["dimensions"] == {"party": party}
          assert enriched["lines"][0]["memo"] == "已归户"
          assert enriched["lines"][1] == result["lines"][1]
        else:
          failure = await mcp.action(script, error=True)
          assert "referenced_targets" in failure["message"]
          assert str(result["lines"][0]["id"]) in failure["message"]
          assert "公司专属资料" not in failure["message"]
          assert await mcp.query(f"accounting_voucher({key!r})") == result
        failure = await mcp.action(f"accounting_delete_draft({key!r})", error=True)
        assert "referenced" in failure["message"]
        assert "公司专属资料" not in failure["message"]

      # Scoped patching and review have the same book boundary and preserve IDs.
      scoped_key = {"book": book, "tx": referenced_tx}
      new_evidence = {**scoped_key, "body": {"append_evidence": foreign["evidence"]}}
      await mcp.action(f"accounting_patch_draft({new_evidence!r})", error=True)
      row = await mcp.query(f"accounting_voucher({scoped_key!r})")
      patch = {
        **scoped_key,
        "body": {"append_evidence": body["evidence"], "memo": "已补件"},
      }
      patched = await mcp.action(f"accounting_patch_draft({patch!r})")
      assert patched["memo"] == "已补件"
      assert patched["evidence"] == row["evidence"] and patched["lines"] == row["lines"]
      report = {
        **scoped_key,
        "body": {"state": "held", "actor": "复核员", "reason": "待复核"},
      }
      held = await mcp.action(f"accounting_review_draft({report!r})")
      assert held["state"] == "held" and held["lines"] == row["lines"]
      await mcp.action(f"accounting_post({scoped_key!r})", error=True)
      report["body"]["state"] = "draft"
      resumed = await mcp.action(f"accounting_review_draft({report!r})")
      assert resumed["state"] == "draft" and len(resumed["review_history"]) == 2

      key = {"book": book, "tx": free["id"]}
      edit = {**key, "voucher": replacement}
      result = await mcp.action(f"accounting_edit_draft({edit!r})")
      assert result["memo"] == replacement["memo"]
      assert (await mcp.action(f"accounting_delete_draft({key!r})"))["deleted"]

    async with graph_uow() as uow:
      assert await journal.transaction(Graph(uow), other, linked["id"]) == before

  async_runner.run(journey())
