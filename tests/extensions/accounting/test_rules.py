"""Rules that must agree wherever vouchers are posted, imported, summarized or traced."""

from fractions import Fraction
from typing import Any, cast
from uuid import uuid4

from fastapi import FastAPI
import httpx
from pydantic import ValidationError
import pytest

from extensions.accounting import catalog, gnucash, settlements
from extensions.accounting.api import api
from extensions.accounting.domain import Book, Commodity, Definition, Problem
from extensions.accounting.gnucash_xml import Parsed
from extensions.accounting.graph import Graph, content
from extensions.accounting.program import PROGRAM
from app.business.extension_program.contract import ProgramContext
from inkcre_core.persistence.info_base.uow import graph_uow


class Rest:
  def __init__(self, client, book, accounts):
    self.client, self.root, self.book = client, f"/books/{book}", book
    self.accounts = accounts

  async def __call__(self, method, path, body=None, *, status=200, **params):
    response = await self.client.request(
      method, self.root + path, json=body, params=params or None
    )
    assert response.status_code == status, response.text
    return response.json()

  def entry(self, day, debit, credit, value, **fields):
    lines = [
      {"account_id": self.accounts[name], "side": side, "value": value}
      for name, side in ((debit, "debit"), (credit, "credit"))
    ]
    return {"date": day, "lines": lines, **fields}

  async def post(self, *entry, party=None):
    body = self.entry(*entry)
    if party:
      body["lines"][0]["dimensions"] = {"party": party}
    draft = await self("POST", "/transactions", body)
    return await self("POST", f"/transactions/{draft['id']}/post", {})

  async def reverse(self, tx, *, status=200):
    body = {"date": "2026-12-31", "reason": "更正"}
    return await self("POST", f"/transactions/{tx}/reverse", body, status=status)

  async def define(self, kind, rows):
    body = {"key": uuid4().hex, "name": "自定义", "kind": kind, "rows": rows}
    return (await self("POST", "/report-definitions", body))["id"]


def scenario(run):
  async def execute():
    application = FastAPI()
    application.include_router(api)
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
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=application), base_url="http://accounting.test"
    ) as client:
      await run(Rest(client, book, accounts))

  return execute()


async def period_profit(rest):
  definition = await rest.define(
    "income-statement",
    [{"key": "p", "label": "利润", "rules": [{"categories": ["income", "expense"]}]}],
  )
  return definition, await rest("GET", f"/reports/{definition}", period="2026", trace=True)


@pytest.mark.database
def test_a_reversal_is_corrected_by_a_new_voucher(async_runner):
  async def run(rest):
    await rest.post("2026-12-01", "cash", "income", "120")
    transfer = await rest(
      "POST", "/periods/2026-12/profit-transfer", {"account_id": rest.accounts["retained"]}
    )
    await rest("POST", f"/transactions/{transfer['id']}/post", {})
    reversal = await rest.reverse(transfer["id"])
    problem = await rest.reverse(reversal["id"], status=409)
    assert "new voucher" in problem["issues"][0]["message"]
    _, report = await period_profit(rest)
    assert report["reconciliation"]["profit"] == "120"
    assert report["can_issue"]

  async_runner.run(scenario(run))


async def reverse_reversal(rest, reversal):
  """Record a chain the way it was recorded before the rule."""
  async with graph_uow() as uow:
    graph = Graph(uow)
    block = await graph.block(reversal, "transaction")
    original = content(block)
    await graph.write(block, {**original, "kind": "normal"})
  chained = (await rest.reverse(reversal))["id"]
  async with graph_uow() as uow:
    graph = Graph(uow)
    await graph.write(await graph.block(reversal, "transaction"), original)
    block = await graph.block(chained, "transaction")
    await graph.write(block, {**content(block), "original_kind": "reversal"})
  return chained


@pytest.mark.database
def test_rebuilding_repairs_chains_recorded_before_the_rule(async_runner):
  async def run(rest):
    async with graph_uow() as uow:
      party = (await catalog.add_party(Graph(uow), rest.book, PARTY))["id"]
    await rest.post("2026-11-01", "cash", "retained", "1")
    sale = await rest.post("2026-12-01", "receivable", "income", "120", party=party)
    transfer = await rest(
      "POST", "/periods/2026-12/profit-transfer", {"account_id": rest.accounts["retained"]}
    )
    await rest("POST", f"/transactions/{transfer['id']}/post", {})
    chains = []
    for source, times in ((transfer["id"], 3), (sale["id"], 2)):
      tx = (await rest.reverse(source))["id"]
      for _ in range(times - 1):
        tx = await reverse_reversal(rest, tx)
        chains.append(tx)

    definition, _ = await period_profit(rest)
    report = await rest("GET", f"/reports/{definition}", period="2026")
    assert not report["can_issue"]
    [failed] = [item for item in report["checks"] if item["key"] == "chained_reversals"]
    assert failed["problems"] == [
      {"transaction_id": tx, "period": "2026-12"} for tx in chains
    ]
    await rest("POST", f"/reports/{definition}/issue", status=409, period="2026")
    await rest("GET", f"/reports/{definition}", status=409, period="2026", format="csv")
    # Earlier statements do not depend on the chain.
    await rest("POST", f"/reports/{definition}/issue", period="2026-11")
    async with graph_uow() as uow:
      with pytest.raises(Problem, match="rebuild the monthly summaries"):
        await settlements.pending_items(Graph(uow), rest.book, offset=0, limit=10)

    await rest("POST", "/periods/2026-12/rebuild-summary")
    _, report = await period_profit(rest)
    assert report["reconciliation"]["profit"] == "120"
    await rest("POST", f"/reports/{definition}/issue", period="2026")
    async with graph_uow() as uow:
      pending = await settlements.pending_items(Graph(uow), rest.book, offset=0, limit=10)
    assert [(row["transaction_id"], row["remaining"]) for row in pending["rows"]] == [
      (chains[-1], "120")
    ]
    # The restored sale is an ordinary voucher again.
    await rest.reverse(chains[-1])

  async_runner.run(scenario(run))


@pytest.mark.database
def test_period_status_agrees_with_posting(async_runner):
  async def run(rest):
    action = {"reason": "月结"}
    draft = await rest(
      "POST", "/transactions", rest.entry("2026-11-05", "cash", "income", "1")
    )
    await rest("DELETE", f"/transactions/{draft['id']}")
    closed = await rest("POST", "/periods/2026-12/close", action)
    assert closed["closed"] and not closed["accepts_postings"]
    november = await rest("GET", "/periods/2026-11")
    assert not november["closed"] and not november["accepts_postings"]
    draft = await rest(
      "POST", "/transactions", rest.entry("2026-11-05", "cash", "income", "1")
    )
    await rest("POST", f"/transactions/{draft['id']}/post", {}, status=422)
    assert (await rest("GET", "/periods/2027-01"))["accepts_postings"]
    reopened = await rest("POST", "/periods/2026-12/reopen", action)
    assert reopened["accepts_postings"]
    assert (await rest("GET", "/periods/2026-11"))["accepts_postings"]
    await rest("POST", f"/transactions/{draft['id']}/post", {})

  async_runner.run(scenario(run))


@pytest.mark.database
def test_traces_add_up_to_every_report_row(async_runner):
  async def run(rest):
    async with graph_uow() as uow:
      party = {"party": (await catalog.add_party(Graph(uow), rest.book, PARTY))["id"]}
    await rest.post("2026-11-05", "cash", "income", "70")
    await rest.post("2026-12-05", "cash", "income", "120")
    await rest.post("2026-12-06", "expense", "cash", "30")
    await rest.post("2026-12-07", "receivable", "income", "15", **party)
    transfer = await rest(
      "POST", "/periods/2026-11/profit-transfer", {"account_id": rest.accounts["retained"]}
    )
    await rest("POST", f"/transactions/{transfer['id']}/post", {})
    metrics = {
      "balance-sheet": (
        "opening",
        "closing",
        "debit",
        "credit",
        "party_debit",
        "party_credit",
      ),
      "income-statement": ("closing", "debit", "credit"),
    }
    for kind, names in metrics.items():
      rows: list[dict[str, Any]] = [
        {
          "key": f"{category}-{metric}",
          "label": metric,
          "rules": [{"categories": [category], "metric": metric, "sign": -1}],
        }
        for category in ("asset", "income", "expense", "equity")
        for metric in names
      ]
      rows.append({"key": "sum", "label": "合计", "terms": {row["key"]: 1 for row in rows}})
      definition = await rest.define(kind, rows)
      report = await rest("GET", f"/reports/{definition}", period="2026-12", trace=True)
      for row in report["rows"]:
        traced = sum(Fraction(item["amount"]) for item in report["trace"][row["key"]])
        assert traced == Fraction(row["value"]), (kind, row["key"])
      values = {row["key"]: row["value"] for row in report["rows"]}
      assert values["income-closing"] == "135"
      assert values["asset-debit"] == "-135"
    # A definition saved before the rule is reported, not silently misread.
    body = {"key": uuid4().hex, "name": "旧", "kind": "income-statement"}
    rule = {"categories": ["income"], "metric": "opening"}
    rows = [{"key": "old", "label": "旧", "rules": [rule]}]
    await rest("POST", "/report-definitions", {**body, "rows": rows}, status=422)
    definition = await rest.define(
      "income-statement", [{**rows[0], "rules": [{"categories": ["income"]}]}]
    )
    async with graph_uow() as uow:
      graph = Graph(uow)
      block = await graph.block(definition, "report_definition")
      saved = content(block)
      saved["rows"][0]["rules"][0]["metric"] = "opening"
      await graph.write(block, saved)
    problem = await rest("GET", f"/reports/{definition}", status=422, period="2026-12")
    assert problem["issues"][0]["row"] == "old"

  async_runner.run(scenario(run))


PARTY = catalog.Party(name="客户")


@pytest.mark.database
def test_rest_and_program_share_incomplete_foreign_drafts(async_runner):
  async def run(rest):
    async with graph_uow() as uow:
      dollar = await catalog.add_commodity(Graph(uow), rest.book, Commodity(code="USD"))

    async def program(name, **args):
      function = next(item for item in PROGRAM.functions if item.name == name)
      async with graph_uow() as uow:
        context = ProgramContext(uow, cast(Any, None))
        return await function.call(context, {"book": rest.book, **args})

    entry = rest.entry("2026-12-05", "cash", "income", "10", currency_id=dollar["id"])
    ours = await rest("POST", "/transactions", entry)
    theirs = await program("create_draft", voucher=entry)
    for tx in (ours["id"], theirs["id"]):
      seen = await rest("GET", f"/transactions/{tx}")
      assert seen == await program("voucher", tx=tx)
      assert {line["quantity"] for line in seen["lines"]} == {None}
      await rest("POST", f"/transactions/{tx}/post", {}, status=422)
      for line in entry["lines"]:
        line.update(quantity="72", base_value="72")
      complete = {**entry, "exchange_rate": "7.2"}
      if tx == ours["id"]:
        await program("edit_draft", tx=tx, voucher=complete)
        posted = await rest("POST", f"/transactions/{tx}/post", {})
      else:
        await rest("PUT", f"/transactions/{tx}", complete)
        posted = await program("post", tx=tx)
      assert posted["state"] == "posted" and posted["lines"][0]["base_value"] == "72"

  async_runner.run(scenario(run))


def imported(quantity, state="posted"):
  unit = ("CURRENCY", "CNY")
  account = {
    "postable": True,
    "cash": False,
    "inactive": False,
    "cash_flow": None,
    "source_code": "",
    "parent": "",
    "unit": unit,
    "scu": 100,
    "lots": [],
  }
  line = {
    "memo": "",
    "cash_flow": None,
    "reconcile_state": "n",
    "lot": "",
    "reconcile_date": None,
    "slots": {},
  }
  return Parsed(
    guid=uuid4().hex,
    commodities={unit: 100},
    accounts={
      "a": {
        **account,
        "guid": "a",
        "name": "应收",
        "kind": "RECEIVABLE",
        "category": "asset",
        "open_items": True,
      },
      "i": {
        **account,
        "guid": "i",
        "name": "收入",
        "kind": "INCOME",
        "category": "income",
        "open_items": False,
      },
    },
    transactions={
      "t": {
        "guid": "t",
        "memo": "",
        "date": "2026-12-05",
        "original_number": "",
        "unit": unit,
        "kind": "normal",
        "state": state,
        "void_reason": None,
        "slots": {},
        "lines": [
          {
            **line,
            "external_guid": "1",
            "account_guid": "a",
            "side": "debit",
            "value": "10000",
            "quantity": quantity,
          },
          {
            **line,
            "external_guid": "2",
            "account_guid": "i",
            "side": "credit",
            "value": "10000",
            "quantity": "10000",
          },
        ],
      }
    },
  )


@pytest.mark.database
def test_imports_use_the_same_amount_rules_and_stay_reversible(async_runner):
  async def run(rest):
    async with graph_uow() as uow:
      graph = Graph(uow)
      options = gnucash.ImportOptions(base_currency="CNY")
      overview, *_ = await gnucash.assess(graph, imported("9999"), options)
      assert not overview["can_commit"]
      problem = next(item for item in overview["issues"] if item["field"] == "quantity")
      assert (problem["guid"], problem["line"]) == ("t", 1)
      voided, *_ = await gnucash.assess(graph, imported("9999", "void"), options)
      assert voided["can_commit"]

      parsed = imported("10000")
      overview, _, existing, rates = await gnucash.assess(graph, parsed, options)
      assert overview["can_commit"], overview["issues"]
      units = await gnucash.import_commodities(graph, rest.book, parsed)
      base = (await catalog.get_book(graph, rest.book))["base_currency_id"]
      accounts = await gnucash.import_accounts(graph, rest.book, parsed, units, base)
      await gnucash.import_transactions(
        graph, rest.book, parsed, existing, rates, units, accounts, {}, None
      )
      parsed.accounts["a"]["unit"] = ("CURRENCY", "USD")
      changed, *_ = await gnucash.assess(
        graph, parsed, options.model_copy(update={"book_id": rest.book})
      )
      assert [(item["field"], item["guid"]) for item in changed["issues"]] == [
        ("commodity", "a")
      ]
      unstated = imported("9999")
      unstated.accounts["a"]["unit"] = unstated.accounts["i"]["unit"] = None
      for book in (None, rest.book):
        overview, *_ = await gnucash.assess(
          graph, unstated, options.model_copy(update={"book_id": book})
        )
        assert not overview["can_commit"]
    # GnuCash does not require a party on receivables, and history cannot gain one.
    [voucher] = (await rest("GET", "/transactions"))["rows"]
    await rest.reverse(voucher["id"])

  async_runner.run(scenario(run))


def test_definitions_reject_rows_a_statement_cannot_calculate():
  row = {
    "key": "r",
    "label": "r",
    "rules": [{"categories": ["income"], "metric": "party_debit"}],
  }
  with pytest.raises(ValidationError, match="r: party_debit is not available"):
    Definition.model_validate(
      {"key": "d", "name": "d", "kind": "income-statement", "rows": [row]}
    )
  Definition.model_validate(
    {"key": "d", "name": "d", "kind": "balance-sheet", "rows": [row]}
  )
  row["rules"][0]["metric"] = "closing"
  with pytest.raises(ValidationError, match="takes no rows"):
    Definition.model_validate(
      {"key": "d", "name": "d", "kind": "trial-balance", "rows": [row]}
    )


@pytest.mark.database
def test_settlement_preflight_on_legacy_and_new_accounts(async_runner):
  async def run(rest):
    legacy = await rest(
      "POST", "/accounts", {"code": "2241", "name": "其他应付款", "category": "liability"}
    )
    account = rest.accounts["liability"] = legacy["id"]
    first = rest.entry("2026-03-05", "expense", "liability", "210.01")
    draft = await rest("POST", "/transactions", first)
    second = await rest(
      "POST", "/transactions", rest.entry("2026-03-05", "cash", "income", "2.50")
    )
    path = f"/transactions/{draft['id']}"
    result = await rest("GET", path + "/validation")
    assert result["valid"] and not result["issues"]
    (warning,) = result["warnings"]
    assert (
      warning["party_missing"] and warning["line"] == 2 and warning["account_id"] == account
    )
    batch = {"transactions": [second["id"], draft["id"]]}
    assert (await rest("POST", "/transactions/validate", batch))[1] == result
    await rest("PATCH", f"/accounts/{account}", {"open_items": True})
    ok, blocked = await rest("POST", "/transactions/validate", batch)
    assert ok["valid"] and not ok["warnings"] and not blocked["valid"]
    assert blocked["issues"][0]["field"] == "dimensions.party"
    await rest("POST", path + "/post", {}, status=422)
    party = await rest("POST", "/parties", {"name": "示例往来方"})
    first["lines"][1]["dimensions"] = {"party": party["id"]}
    await rest("PUT", path, first)
    updated = await rest("GET", path + "/validation")
    assert updated["valid"] and updated["warnings"] == []
    await rest("POST", path + "/post", {})
    await rest("PATCH", f"/accounts/{account}", {"open_items": False}, status=409)
    page = await rest("GET", "/transactions", state="posted")
    (row,) = page["rows"]
    assert row["debit"] == row["credit"] == "210.01"
    assert row["party_ids"] == [party["id"]] and row["evidence_count"] == 0

  async_runner.run(scenario(run))


@pytest.mark.database
def test_party_balances_without_settlement_include_only_selected_drafts(async_runner):
  async def run(rest):
    account = (
      await rest(
        "POST",
        "/accounts",
        {"code": "2241", "name": "其他应付款", "category": "liability"},
      )
    )["id"]
    rest.accounts["liability"] = account
    party = (await rest("POST", "/parties", {"name": "合成往来方"}))["id"]
    first = rest.entry("2026-03-05", "expense", "liability", "50")
    first["lines"][1]["dimensions"] = {"party": party}
    first["lines"][1]["value"] = "30"
    first["lines"].append({"account_id": account, "side": "credit", "value": "20"})
    initial = await rest("POST", "/transactions", first)
    validation = await rest("GET", f"/transactions/{initial['id']}/validation")
    assert validation["valid"] and not validation["issues"]
    (warning,) = validation["warnings"]
    assert warning["lines"] == [2, 3]
    assert warning["line"] == 3 and warning["missing_party_lines"] == [3]
    assert warning["account_code"] == "2241"
    await rest("POST", f"/transactions/{initial['id']}/post", {})

    second = rest.entry("2026-03-06", "expense", "liability", "10")
    second["lines"][1]["dimensions"] = {"party": party}
    draft = await rest("POST", "/transactions", second)
    held = await rest("POST", "/transactions", second)
    await rest(
      "POST",
      f"/transactions/{held['id']}/review",
      {"state": "held", "reason": "测试暂缓", "actor": "审核"},
    )
    future = {**second, "date": "2026-04-01"}
    await rest("POST", "/transactions", future)
    path = "/ledgers/party-balances"
    posted = await rest("GET", path, account=account, end="2026-03-31")
    rows = {row["party_id"]: row for row in posted["rows"]}
    assert rows[party]["balance"] == "-30"
    assert rows[None]["balance"] == "-20" and rows[None]["party_missing"]
    assert not rows[party]["open_items"]
    assert rows[party]["party_name"] == "合成往来方"
    assert posted["scope"]["basis"] == "posted"
    preview = await rest("GET", path, end="2026-03-31", include_drafts=True)
    rows = {row["party_id"]: row for row in preview["rows"]}
    assert rows[party]["balance"] == "-40"
    assert rows[party]["posted_balance"] == "-30"
    assert rows[party]["draft_difference"] == "-10"
    assert rows[None]["balance"] == "-20"
    assert preview["scope"]["basis"] == "posted_with_drafts"
    assert preview["scope"]["included_draft_ids"] == [draft["id"]]
    assert preview["scope"]["excluded_drafts"] == [
      {"id": held["id"], "date": "2026-03-06", "reason": "held"}
    ]
    filtered = await rest("GET", path, party=party)
    assert [row["party_id"] for row in filtered["rows"]] == [party]
    assert (await rest("GET", "/ledgers/open-items"))["rows"] == []

  async_runner.run(scenario(run))
