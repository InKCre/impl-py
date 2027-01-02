from datetime import date

import pytest

from extensions.accounting import catalog, journal
from extensions.accounting.domain import Book, Commodity, Line, Voucher
from extensions.accounting.graph import Graph
from extensions.accounting.report_rules import official_line_numbers
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from tests.extension_program.harness import serve_extension


async def new_book(graph):
  book = (
    await catalog.create_book(
      graph,
      Book(
        name="迁移复核",
        entity="甲企业",
        base_currency=Commodity(code="CNY"),
        template="small-enterprise-cn",
      ),
    )
  )["id"]
  chart = {a["code"]: a["id"] for a in await catalog.list_accounts(graph, book)}
  definitions = {d["kind"]: d for d in await catalog.definitions(graph, book)}
  return book, chart, definitions


async def source(graph, book, text):
  block = await graph.uow.blocks.create(BlockForm(resolver="core.text.v1", content=text))
  await graph.links([(block.id, book, "book")])
  return block.id


async def draft(graph, book, chart, when, amount, *, expense=None):  # noqa: PLR0913
  lines = [
    Line(account_id=chart["1002"], side="debit", value=amount),
    Line(account_id=chart["5001"], side="credit", value=amount),
  ]
  if expense is not None:
    lines = [
      Line(account_id=chart["1002"], side="credit", value=amount),
      Line(
        account_id=chart["5603"],
        side="debit",
        value=amount,
        financial_expense=expense if expense != "unknown" else None,
      ),
    ]
  return await journal.draft(
    graph, book, Voucher(date=date.fromisoformat(when), lines=lines)
  )


def rows(report):
  return {row["key"]: row for row in report["rows"]}


@pytest.mark.database
def test_migration_trial_via_mcp(async_runner, monkeypatch):
  async def run():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book, chart, definitions = await new_book(graph)
      opening_source = await source(
        graph, book, "2025 年底科目余额表，银行存款借方100，利润分配贷方100"
      )
      archive_source = await source(
        graph, book, "2025 年利润表：营业收入20，营业利润20，利润总额20，净利润20"
      )
      entry = await draft(graph, book, chart, "2026-05-01", "10")
      await journal.post(graph, book, entry["id"], None)
      pending = await draft(graph, book, chart, "2026-07-01", "5")
    opening = {
      "date": "2026-01-01",
      "evidence": [opening_source],
      "balances": [
        {"account_id": chart["1002"], "balance": "100"},
        {"account_id": chart["3104"], "balance": "-100"},
      ],
    }
    sheet = {
      "book": book,
      "definition": definitions["balance-sheet"]["id"],
      "period": "2026-Q4",
    }
    income = {
      "book": book,
      "definition": definitions["income-statement"]["id"],
      "period": "2026",
    }
    archive = {
      "period": "2025",
      "definition_version": definitions["income-statement"]["version"],
      "evidence": [archive_source],
      "rows": dict.fromkeys(official_line_numbers(definitions["income-statement"]), "0"),
    }
    for key in ("1", "21", "30", "32"):
      archive["rows"][key] = "20"
    sheet_archive = {
      "period": "2025",
      "definition_version": definitions["balance-sheet"]["version"],
      "evidence": [opening_source],
      "rows": dict.fromkeys(official_line_numbers(definitions["balance-sheet"]), "0"),
    }
    for key in ("1", "15", "30", "51", "52", "53"):
      sheet_archive["rows"][key] = "100"
    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      normal = await mcp.query(f"accounting_report({sheet!r})")
      assert rows(normal)["1"]["value"] == "10"
      assert normal["scope"]["fiscal_opening_basis"] == "recorded_movements_only"
      assert normal["scope"]["first_posted_date"] == "2026-05-01"
      assert normal["comparison_basis"] == "missing_recorded_activity"
      archived_sheet = await mcp.query(
        f"accounting_report({sheet | {'prior_year': sheet_archive}!r})"
      )
      assert (
        rows(archived_sheet)["1"]["value"],
        rows(archived_sheet)["1"]["comparison"],
      ) == ("10", "100")
      assert archived_sheet["scope"]["fiscal_opening_basis"] == "recorded_movements_only"
      matching_args = {**sheet, "prior_year": sheet_archive, "opening_trial": opening}
      matching = await mcp.query(f"accounting_report({matching_args!r})")
      assert (rows(matching)["1"]["value"], rows(matching)["1"]["comparison"]) == (
        "110",
        "100",
      )
      mismatching = {
        **sheet_archive,
        "rows": {
          key: "200" if value == "100" else value
          for key, value in sheet_archive["rows"].items()
        },
      }
      mismatching_args = {**matching_args, "prior_year": mismatching}
      await mcp.query(f"accounting_report({mismatching_args!r})", error=True)
      for quarter, expected in (
        ("2026-Q1", "100"),
        ("2026-Q2", "110"),
        ("2026-Q3", "115"),
        ("2026-Q4", "115"),
        ("2026", "115"),
      ):
        trial_args = {
          **sheet,
          "period": quarter,
          "opening_trial": opening,
          "include_drafts": True,
          "trace": True,
        }
        trial = await mcp.query(f"accounting_report({trial_args!r})")
        bank = rows(trial)["1"]
        assert (bank["value"], bank["comparison"], bank["opening_trial_difference"]) == (
          expected,
          "100",
          "100",
        )
        assert trial["comparison_basis"] == "sourced_opening_trial"
        assert trial["scope"]["opening_trial"]["evidence"] == [opening_source]
        assert "migration_trial" in trial["issue_blockers"]
        assert not trial["can_issue"]
      assert pending["id"] in trial["scope"]["included_draft_ids"]
      balance_args = {
        "book": book,
        "start": "2026-10-01",
        "end": "2026-12-31",
        "include_drafts": True,
        "opening_trial": opening,
      }
      balance = await mcp.query(f"accounting_balances({balance_args!r})")
      bank = next(row for row in balance["rows"] if row["id"] == chart["1002"])
      assert (bank["opening"], bank["closing"]) == ("115", "115")
      assert balance["scope"]["balance_basis"] == "sourced_opening_trial"
      annual = await mcp.query(f"accounting_report({income!r})")
      assert annual["comparison_basis"] == "missing_recorded_activity"
      compared = await mcp.query(
        f"accounting_report({income | {'prior_year': archive, 'include_drafts': True}!r})"
      )
      assert rows(compared)["32"]["value"] == "15"
      assert rows(compared)["32"]["comparison"] == "20"
      assert compared["comparison_basis"] == "sourced_prior_year"
      wrong = {**archive, "rows": {**archive["rows"], "32": "21"}}
      await mcp.query(f"accounting_report({income | {'prior_year': wrong}!r})", error=True)
      unbalanced = {**opening, "balances": opening["balances"][:1]}
      await mcp.query(
        f"accounting_report({sheet | {'opening_trial': unbalanced}!r})", error=True
      )
      missing = {**opening, "evidence": [2147483647]}
      await mcp.query(
        f"accounting_report({sheet | {'opening_trial': missing}!r})", error=True
      )
      # Recreating historical ledger activity invalidates both temporary overlays.
      async with graph_uow() as uow:
        graph = Graph(uow)
        entry = await draft(graph, book, chart, "2025-12-31", "20")
        await journal.post(graph, book, entry["id"], None)
      await mcp.query(
        f"accounting_report({income | {'prior_year': archive}!r})", error=True
      )
      await mcp.query(
        f"accounting_report({sheet | {'opening_trial': opening}!r})", error=True
      )

  async_runner.run(run())


@pytest.mark.database
def test_classified_interest_in_existing_statement(async_runner, monkeypatch):
  async def run():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book, chart, definitions = await new_book(graph)
      interest = await draft(graph, book, chart, "2026-05-01", "10", expense="unknown")
      fee = await draft(graph, book, chart, "2026-05-02", "2", expense="other")
      for item in (interest, fee):
        await journal.post(graph, book, item["id"], None)
      interest = await journal.transaction(graph, book, interest["id"])
    income = {
      "book": book,
      "definition": definitions["income-statement"]["id"],
      "period": "2026",
      "trace": True,
    }
    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      old = await mcp.query(f"accounting_report({income!r})")
      assert rows(old)["18"]["value"] == "12"
      assert rows(old)["19"]["value"] == "0"
      check = next(
        item for item in old["checks"] if item["key"] == "financial_expense_classification"
      )
      posting = next(
        line["id"] for line in interest["lines"] if line["account_id"] == chart["5603"]
      )
      assert not check["ok"] and check["problems"][0]["posting_id"] == posting
      mcp.grant(write=True)
      args = {
        "book": book,
        "tx": interest["id"],
        "posting": posting,
        "body": {
          "financial_expense": "interest",
          "reason": "已核对银行利息单",
          "actor": "复核人",
        },
      }
      await mcp.action(f"accounting_classify_financial_expense({args!r})")
      revised = await mcp.query(f"accounting_report({income!r})")
      assert rows(revised)["19"]["value"] == "10"
      assert revised["trace"]["19"][0]["posting_id"] == posting
      assert next(
        item
        for item in revised["checks"]
        if item["key"] == "financial_expense_classification"
      )["ok"]
      reverse_args = {
        "book": book,
        "tx": interest["id"],
        "body": {"date": "2026-05-03", "reason": "冲销"},
      }
      reversal = await mcp.action(f"accounting_reverse({reverse_args!r})")
      assert any(line["financial_expense"] == "interest" for line in reversal["lines"])
      corrected = await mcp.query(f"accounting_report({income!r})")
      assert (rows(corrected)["18"]["value"], rows(corrected)["19"]["value"]) == ("2", "0")
      correction = {**args, "body": {"financial_expense": "other", "reason": "更正分类"}}
      await mcp.action(f"accounting_classify_financial_expense({correction!r})")
      reversal_args = {"book": book, "tx": reversal["id"]}
      saved = await mcp.query(f"accounting_voucher({reversal_args!r})")
      assert any(line["financial_expense"] == "other" for line in saved["lines"])

  async_runner.run(run())


@pytest.mark.database
def test_opening_journal_and_previous_cash_via_mcp(async_runner, monkeypatch):
  async def run():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book, chart, definitions = await new_book(graph)
      doc = await source(graph, book, "期初及比较资料")
    bank, capital = chart["1002"], chart["3001"]
    cash = definitions["cash-flow"]
    income = definitions["income-statement"]
    numbers = dict.fromkeys(official_line_numbers(cash), "0")
    numbers.update({"21": "102", "22": "102"})
    args = {
      "book": book,
      "opening": {
        "date": "2026-01-01",
        "evidence": [doc],
        "balances": [
          {"account_id": bank, "balance": "100"},
          {"account_id": capital, "balance": "-100"},
        ],
      },
      "comparisons": [
        {
          "definition": cash["id"],
          "comparison": {
            "period": "2025",
            "definition_version": cash["version"],
            "evidence": [doc],
            "rows": numbers,
          },
        }
      ],
    }
    key = {"book": book, "definition": cash["id"], "period": "2026"}
    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      mcp.grant(write=True)
      numbers["21"] = "0"
      await mcp.action(f"accounting_opening_draft({args!r})", error=True)
      numbers["21"] = "102"
      draft = await mcp.action(f"accounting_opening_draft({args!r})")
      assert draft["kind"] == "opening" and draft["date"] == "2025-12-31"
      await mcp.action(f"accounting_opening_draft({args!r})", error=True)
      await mcp.action(f"accounting_post({{'book':{book},'tx':{draft['id']}}})")
      await mcp.action(f"accounting_opening_draft({args!r})", error=True)
      prior = await mcp.query(f"accounting_report({key | {'period': '2025'}!r})")
      assert "before_book_start" in prior["issue_blockers"]
      profit = await mcp.query(f"accounting_report({key | {'definition': income['id']}!r})")
      assert profit["comparison_basis"] == "missing_recorded_activity"
      correction = {
        "book": book,
        "voucher": {
          "date": "2026-06-01",
          "evidence": [doc],
          "lines": [
            {
              "account_id": bank,
              "side": "debit",
              "value": "2",
              "cash_flow": "inkcre:opening-cash-adjustment",
            },
            {
              "account_id": chart["5603"],
              "side": "credit",
              "value": "2",
              "financial_expense": "interest",
            },
          ],
        },
      }
      tx = await mcp.action(f"accounting_create_draft({correction!r})")
      trial = await mcp.query(f"accounting_report({key | {'include_drafts': True}!r})")
      assert not trial["can_issue"] and rows(trial)["21"]["value"] == "102"
      await mcp.action(f"accounting_post({{'book':{book},'tx':{tx['id']}}})")
      report = await mcp.query(f"accounting_report({key!r})")
      assert report["can_issue"] and report["opening_voucher"] == draft["id"]
      assert rows(report)["20"]["value"] == "0"
      assert rows(report)["21"]["value"] == rows(report)["22"]["comparison"] == "102"
      issued = await mcp.action(f"accounting_issue_report({key!r})")
      saved = await mcp.query(
        f"accounting_issued_report({{'book':{book},'report':{issued['id']},'trace':True}})"
      )
      assert saved["rows"] == report["rows"]
      assert {e["transaction_id"] for e in saved["trace"]["21"]} == {draft["id"], tx["id"]}

  async_runner.run(run())
