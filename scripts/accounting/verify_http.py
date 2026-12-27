"""Verify the accounting contract on a disposable, explicitly enabled local Peer."""

import argparse
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from datetime import date
from fractions import Fraction
import gzip
from io import BytesIO
import os
from pathlib import Path
import random
import re
import sys
from time import monotonic, sleep

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from inkcre_core.auth import create_peer_jwt
from scripts.accounting.gnucash_totals import summarize

PREFIX = "/accounting"


class Peer:
  def __init__(self, origin: str):
    if httpx.URL(origin).host not in {"127.0.0.1", "localhost", "::1"}:
      raise ValueError("Accounting checks require a disposable loopback Peer")
    self.admission_seconds: list[float] = []
    self.client = httpx.Client(
      base_url=origin,
      trust_env=False,
      timeout=90,
      headers={
        "Authorization": "Bearer "
        + create_peer_jwt(os.environ["JWT_SECRET"], lifetime_seconds=1200)
      },
    )

  def call(self, method, path, *, status=200, **kwargs):
    response = self.client.request(method, PREFIX + path, **kwargs)
    assert response.status_code == status, (
      method,
      path,
      response.status_code,
      response.text[:1200],
    )
    return response

  def get(self, path, **kwargs):
    return self.call("GET", path, **kwargs).json()

  def post(self, path, data=None, **kwargs):
    return self.call("POST", path, json=data, **kwargs).json()

  def accounts(self, base, key="code"):
    rows = self.get(base + "/accounts", params={"tree": False})
    return {row[key]: row["id"] for row in rows}

  def definitions(self, base):
    rows = self.get(base + "/report-definitions")
    ids = {row["key"]: row["id"] for row in rows}
    assert len(ids) == len(rows), base
    return ids

  def submit(self, path, **kwargs):
    started = monotonic()
    response = self.call("POST", path, status=202, **kwargs)
    result = response.json()
    elapsed = monotonic() - started
    assert response.headers["Location"] == f"{PREFIX}/imports/gnucash/{result['id']}"
    assert result["job_id"] and elapsed < 10
    self.admission_seconds.append(elapsed)
    return result

  def wait_import(self, accepted, *, status="finished"):
    deadline = monotonic() + 90
    while monotonic() < deadline:
      state = self.get(f"/imports/gnucash/{accepted['id']}")
      if state["status"] not in {"pending", "running"}:
        assert state["phase"] == accepted["phase"] and state["status"] == status, state
        return state
      sleep(0.1)
    raise AssertionError(f"import {accepted['id']} did not finish")

  def upload(self, raw, name="GnuCash", *, status="finished", **params):
    return self.wait_import(
      self.submit("/imports/gnucash", content=raw, params={"name": name, **params}),
      status=status,
    )

  def commit(self, preview, *, status="finished", **kwargs):
    return self.wait_import(
      self.submit(f"/imports/gnucash/{preview['id']}/commit", **kwargs), status=status
    )


def at(month, day):
  return f"2026-{month:02d}-{day:02d}"


def report_rows(report, column="value", *, trace=False):
  rows = report["rows"]
  label = report["definition"]["key"], report["period"], column
  values = {row["key"]: Fraction(row[column]) for row in rows}
  assert values and len(values) == len(rows), label
  if trace:
    entries = report["trace" if column == "value" else "comparison_trace"]
    for key, value in values.items():
      assert sum(Fraction(item["amount"]) for item in entries[key]) == value, (*label, key)
  return values


def check_report(report, expected, *, trace=False):
  key = report["definition"]["key"], report["period"]
  values = report_rows(report, trace=trace)
  assert {k: values.get(k) for k in expected} == expected, key
  assert report["can_issue"], (*key, report["checks"])


def sample_checks(peer, folder):
  checks = 0
  selected = None
  for path in sorted(folder.glob("*.gnucash")):
    raw = path.read_bytes()
    xml = gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw
    dates = {
      stamp[:7] for stamp in re.findall(rb"<ts:date>([0-9]{4}-[0-9]{2}-[0-9]{2})", xml)
    }
    cutoffs = []
    for month in sorted(dates):
      year, number = map(int, month.split(b"-"))
      cutoffs.append(date(year, number, monthrange(year, number)[1]))
    oracle = summarize(BytesIO(xml), cutoffs, 128 * 1024 * 1024)
    preview = peer.upload(raw, name=path.stem)
    first = peer.commit(preview)
    book = first["book_id"]
    assert peer.commit(preview) == first
    assert peer.call("GET", f"/imports/gnucash/{preview['id']}/source").content == raw
    repeated = peer.commit(peer.upload(raw, name=path.stem))
    assert repeated["book_id"] == book and repeated["counts"].get("new", 0) == 0
    assert repeated["counts"]["unchanged"] == oracle["transactions"]
    docs = peer.get(f"/books/{book}/transactions")["rows"]
    assert len(docs) == oracle["transactions"]
    assert sum(doc["state"] == "void" for doc in docs) == oracle["voided"]
    for cutoff, expected in oracle["balances"].items():
      rows = peer.get(
        f"/books/{book}/ledgers/trial-balance", params={"end": cutoff, "quantity": True}
      )["rows"]
      got = {item["external_guid"]: Fraction(item["quantity"]["closing"]) for item in rows}
      assert len(got) == len(rows), (path.name, cutoff)
      assert got == {
        key: Fraction(value) for key, value in expected["quantity_by_account"].items()
      }, (path.name, cutoff, "quantity")
      totals = {item["external_guid"]: Fraction(item["closing"]) for item in rows}
      expected_values = dict.fromkeys(got, Fraction())
      for account, _space, _code, value in expected["value_by_account_and_currency"]:
        expected_values[account] += Fraction(value)
      assert totals == expected_values, (path.name, cutoff, "value")
      checks += len(got)
    if path.name == "xml-datafile.gnucash":
      assert sum(tx["kind"] == "profit_transfer" for tx in docs) == 1
      selected = book, first["source_file_id"], xml
  assert checks and selected
  print(f"官方 XML 逐科目逐期精确核对 {checks} 组")
  return selected


def add_book(peer, name, template=None):
  return peer.post(
    "/books",
    {
      "name": name,
      "entity": name,
      "base_currency": {"code": "CNY"},
      "template": template,
    },
  )["id"]


def write_voucher(peer, book, day, *lines, auto=True, **extra):
  path = f"/books/{book}/transactions"
  draft = peer.post(path, {"date": day, "memo": f"验收凭证 {day}", "lines": lines, **extra})
  if not auto:
    return draft
  return peer.post(f"{path}/{draft['id']}/post")


def line(side, account, amount, **extra):
  return {"account_id": account, "side": side, "value": str(amount), **extra}


debit = partial(line, "debit")
credit = partial(line, "credit")


def imported_checks(peer, book, evidence):
  base = f"/books/{book}"
  accounts = peer.accounts(base, "name")
  income, bank, receivable = (accounts[name] for name in ("Income", "Bank", "AReceivable"))
  for identity in (income, receivable):
    url = f"{base}/accounts/{identity}"
    peer.call("PATCH", url, json={"cash_flow": "operating-receipts"})
  before = peer.get(base + "/ledgers/open-items")["rows"]
  assert any(
    row["party_id"] and Fraction(row["balance"]) == Fraction(97, 50) for row in before
  )

  doc = write_voucher(
    peer, book, "2025-05-01", debit(bank, 50), credit(income, 50), evidence=[evidence]
  )
  item = doc["lines"][0]["id"]
  reconciled = peer.post(
    f"{base}/transactions/{doc['id']}/postings/{item}/reconciliation",
    {"state": "y", "date": "2025-05-01", "reason": "已核对", "evidence_id": evidence},
  )
  assert reconciled["state"] == "y"
  assert reconciled["history"][0]["evidence_id"] == evidence
  peer.post(
    f"{base}/transactions/{doc['id']}/reverse",
    {"date": "2025-05-02", "reason": "复核冲销"},
  )
  definitions = peer.definitions(base)
  expected = {
    "balance-sheet": ("assets", Fraction("201.94")),
    "income-statement": ("profit", Fraction("201.94")),
    "cash-flow": ("closing", Fraction(200)),
  }
  params = {"period": "2025", "trace": True}
  missing = expected.keys() - definitions.keys()
  assert not missing, f"{base} 2025 缺少报表 {sorted(missing)}"
  for kind, (key, value) in expected.items():
    path = f"{base}/reports/{definitions[kind]}"
    report = peer.get(path, params=params)
    check_report(report, {key: value}, trace=True)
    assert any(evidence in item["evidence"] for item in report["trace"][key])
    issued = peer.post(path + "/issue", params={"period": "2025"})
    downloaded = peer.call(
      "GET", f"{base}/issued-reports/{issued['id']}", params={"format": "xlsx"}
    )
    assert downloaded.content.startswith(b"PK")
  history, bank_line = next(
    (entry, posting)
    for entry in peer.get(base + "/transactions")["rows"]
    if entry["state"] == "posted" and entry.get("external_guid")
    for posting in peer.get(f"{base}/transactions/{entry['id']}")["lines"]
    if posting["account_id"] == bank
  )
  amended = peer.post(
    f"{base}/transactions/{history['id']}/postings/{bank_line['id']}/cash-flow",
    {"cash_flow": "financing", "reason": "补录导入账簿分类"},
  )
  assert amended["history"][0]["previous"] is None
  print("同一导入账簿续记、冲销、三表溯源、定稿及 XLSX 往返通过")


def annual_checks(peer, evidence):
  book = add_book(peer, "华星商贸", "small-enterprise-cn")
  general = add_book(peer, "通用账簿", "general")
  empty = add_book(peer, "无模板账簿")
  base = f"/books/{book}"
  ids = peer.definitions(base)
  other = peer.definitions(f"/books/{general}")
  accounts = peer.accounts(base)
  assert len(accounts) == 66
  assert len(peer.get(f"/books/{general}/accounts")) == 7
  reports = {"balance-sheet", "income-statement", "cash-flow", "trial-balance"}
  assert ids.keys() == other.keys() == reports
  assert len(set(ids.values()) | set(other.values())) == 8
  blank = f"/books/{empty}"
  assert not peer.definitions(blank) and not peer.get(blank + "/accounts")
  peer.post(blank + "/templates/general")
  assert peer.definitions(blank).keys() == other.keys()
  assert not peer.get(blank + "/accounts")
  usd = peer.post(f"{base}/commodities", {"code": "USD"})["id"]
  bank = accounts["1002"]
  usd_account = peer.post(
    f"{base}/accounts",
    {
      "code": "1002.USD",
      "name": "美元银行",
      "category": "asset",
      "cash": True,
      "commodity_id": usd,
    },
  )["id"]
  income, expense, ar, capital, retained = (
    accounts[k] for k in ("5001", "5602", "1122", "3001", "3104")
  )
  # Other existing graph blocks are valid dimension objects.
  party_a, party_b = general, empty

  voucher = partial(write_voucher, peer, book)

  def balances(expected, *, quantity=None):
    rows = peer.get(
      base + "/ledgers/trial-balance", params={"quantity": quantity is not None}
    )["rows"]
    by_id = {item["id"]: item for item in rows}
    for account, closing in expected.items():
      assert Fraction(by_id[account]["closing"]) == closing, by_id[account]
    if quantity:
      identity, value = quantity
      assert Fraction(by_id[identity]["quantity"]["closing"]) == value

  def financial(kind, expected, *, trace=False):
    report = peer.get(
      f"{base}/reports/{ids[kind]}", params={"period": "2026", "trace": trace}
    )
    check_report(report, expected, trace=trace)
    return report

  initial = voucher(
    at(1, 5), debit(bank, 10000), credit(capital, 10000), evidence=[evidence]
  )
  balances({bank: 10000, capital: -10000})
  invoice = voucher(
    at(3, 12), debit(ar, 1200, dimensions={"party": party_a}), credit(income, 1200)
  )
  balances({ar: 1200, income: -1200})
  cash = voucher(at(4, 9), debit(bank, 700), credit(ar, 700, dimensions={"party": party_a}))
  settle = {"source_id": cash["lines"][1]["id"], "target_id": invoice["lines"][0]["id"]}
  settlement = peer.post(base + "/settlements", {**settle, "amount": "700"})
  peer.post(base + "/settlements", {**settle, "amount": "1"}, status=422)
  balances({bank: 10700, ar: 500})
  voucher(at(6, 20), debit(bank, 300), credit(ar, 300, dimensions={"party": party_b}))
  balances({bank: 11000, ar: 200})
  wrong = voucher(
    at(9, 3), debit(expense, 360, cash_flow="other-operating-out"), credit(bank, 360)
  )
  balances({bank: 10640, expense: 360})
  financial("income-statement", {"32": 840})
  reverse = peer.post(
    f"{base}/transactions/{wrong['id']}/reverse", {"date": at(9, 4), "reason": "红字更正"}
  )
  assert reverse["reverses_id"] == wrong["id"]
  assert [(item["side"], Fraction(item["base_value"])) for item in reverse["lines"]] == [
    ("debit", -360),
    ("credit", -360),
  ]
  balances({bank: 11000, expense: 0})
  financial("income-statement", {"32": 1200})
  voucher(at(9, 5), debit(expense, 240, cash_flow="other-operating-out"), credit(bank, 240))
  balances({bank: 10760, expense: 240})
  financial("income-statement", {"32": 960})
  voucher(
    at(11, 8),
    debit(usd_account, 100, base_value="720"),
    credit(income, 100, quantity="720", base_value="720"),
    exchange_rate="7.20",
    currency_id=usd,
  )
  balances({bank: 10760, usd_account: 720, income: -1920}, quantity=(usd_account, 100))
  financial("income-statement", {"32": 1680})

  period = base + "/periods/2026-12"

  def transfer():
    draft = peer.post(period + "/profit-transfer", {"account_id": retained})
    return peer.post(f"{base}/transactions/{draft['id']}/post")

  first = transfer()
  balances({income: 0, expense: 0, retained: -1680})
  financial("income-statement", {"32": 1680})
  peer.post(period + "/close", {"reason": "年结"})
  for blocked_day in (at(11, 30), at(12, 31)):
    rejected = voucher(blocked_day, debit(expense, 80), credit(bank, 80), auto=False)
    peer.post(f"{base}/transactions/{rejected['id']}/post", status=422)
    peer.call("DELETE", f"{base}/transactions/{rejected['id']}")
  peer.post(period + "/reopen", {"reason": "补记 12 月银行手续费"})
  balances({income: 0, expense: 0, retained: -1680})
  peer.post(
    f"{base}/transactions/{first['id']}/reverse",
    {"date": at(12, 31), "reason": "冲销首次结转"},
  )
  balances({income: -1920, expense: 240, retained: 0})
  financial("income-statement", {"32": 1680})
  voucher(at(12, 31), debit(expense, 80, cash_flow="other-operating-out"), credit(bank, 80))
  balances({bank: 10680, expense: 320})
  financial("income-statement", {"32": 1600})
  transfer()
  close = peer.post(period + "/close", {"reason": "重新年结"})
  assert [entry["action"] for entry in close["history"]] == ["close", "reopen", "close"]
  assert close["history"][1]["reason"] == "补记 12 月银行手续费"

  balance = financial(
    "balance-sheet", {"30": 11900, "34": 300, "52": 11600, "53": 11900}, trace=True
  )
  financial("income-statement", {"1": 1920, "14": 320, "32": 1600}, trace=True)
  financial(
    "cash-flow", {"7": 1400, "13": 0, "19": 10000, "20": 11400, "22": 11400}, trace=True
  )
  evidence_trace = balance["trace"]["1"]
  assert any(
    item["transaction_id"] == initial["id"] and evidence in item["evidence"]
    for item in evidence_trace
  )
  trial = financial("trial-balance", {})
  assert sum(Fraction(row["value"]) for row in trial["rows"]) == 0
  params = {"start": "2026-01-01", "end": "2026-12-31", "quantity": True}
  before = peer.get(base + "/ledgers/trial-balance", params=params)
  rebuilt = peer.post(base + "/periods/2026-12/rebuild-summary")
  assert rebuilt["transactions"] > 0
  assert peer.get(base + "/ledgers/trial-balance", params=params) == before
  assert len(peer.get(base + "/ledgers/general")["rows"]) == 67
  assert peer.get(base + "/ledgers/detail", params={"account": bank})["rows"]
  assert peer.get(base + "/ledgers/journal")["rows"]
  open_ = peer.get(base + "/ledgers/open-items")
  assert {row["party_id"]: Fraction(row["balance"]) for row in open_["rows"]} == {
    party_a: 500,
    party_b: -300,
  }
  assert open_["settlements"][0]["id"] == settlement["id"]
  peer.post(f"{base}/settlements/{settlement['id']}/revoke", {"reason": "核对撤销"})
  assert not peer.get(base + "/settlements")

  from openpyxl import load_workbook  # pyrefly: ignore [missing-import, untyped-import]

  for identity in ids.values():
    path = f"{base}/reports/{identity}"
    preview = peer.get(path, params={"period": "2026"})
    issued = peer.post(path + "/issue", params={"period": "2026"})
    issued_path = f"{base}/issued-reports/{issued['id']}"
    assert peer.get(issued_path)["rows"] == issued["rows"] == preview["rows"]
    csv = peer.call("GET", issued_path, params={"format": "csv"})
    assert csv.content.startswith(b"\xef\xbb\xbfbook,period,definition,version")
    xlsx = peer.call("GET", issued_path, params={"format": "xlsx"})
    with closing(load_workbook(BytesIO(xlsx.content), read_only=True)) as workbook:
      rows = list(workbook["报表"].values)[1:]
      columns = ("value", "comparison") if preview.get("comparison") else ("value",)
      assert len(rows) == len(issued["rows"])
      for index, column in enumerate(columns, start=6):
        assert all(isinstance(r[index], (int, float)) for r in rows)
        amounts = {r[4]: Fraction(str(r[index])) for r in rows}
        assert amounts == report_rows(issued, column, trace=True)
  print("全年手算账例、四张表三种格式、逐行溯源和定稿核对通过")
  return general


def properties(peer, book):
  path = f"/books/{book}"
  accounts = peer.accounts(path)
  randomizer = random.Random(20261223)
  sample = (randomizer.randrange(1, 10000) for _ in range(12))
  amounts = [f"{cents // 100}.{cents % 100:02}" for cents in sample]
  amount = sum(map(Fraction, amounts), Fraction())
  draft = partial(write_voucher, peer, book, at(2, 1), auto=False)
  drafts = [draft(debit(accounts["100"], v), credit(accounts["400"], v)) for v in amounts]

  def post(draft):
    return peer.post(f"{path}/transactions/{draft['id']}/post")

  # Exercise the lock invariant at low concurrency, with a finite sample.
  with ThreadPoolExecutor(max_workers=3) as executor:
    documents = list(executor.map(post, drafts))
  assert sorted(document["number"] for document in documents) == list(range(1, 13))
  totals = peer.get(path + "/ledgers/trial-balance")["total"]
  assert Fraction(totals["debit"]) == Fraction(totals["credit"]) == amount
  assert Fraction(totals["closing"]) == 0
  for document in documents:
    query = {"date": at(2, 2), "reason": "性质核验"}
    headers = {"Idempotency-Key": str(document["id"])}
    url = f"{path}/transactions/{document['id']}/reverse"
    first = peer.post(url, query, headers=headers)
    assert peer.post(url, query, headers=headers) == first
    peer.post(url, {**query, "reason": "不同请求"}, headers=headers, status=409)
  rows = peer.get(path + "/ledgers/trial-balance")["rows"]
  assert all(
    Fraction(it[field]) == 0 for it in rows for field in ("closing", "debit", "credit")
  )
  print("12 笔随机凭证、3 路并发记账连续编号、红字冲销及幂等核验通过")


def fractional_and_template(peer):
  groups = ("gnc", "book", "act", "cmdty", "trn", "ts", "split")
  ns = " ".join(f'xmlns:{group}="http://www.gnucash.org/XML/{group}"' for group in groups)
  # Value is in CNY. A different quantity requires a distinct account commodity.
  currency = "<cmdty:space>ISO4217</cmdty:space><cmdty:id>CNY</cmdty:id>"
  units = "<cmdty:space>FUND</cmdty:space><cmdty:id>UNIT</cmdty:id>"

  def part(identity, account, sign, quantity):
    return (
      f"<trn:split><split:id>{identity}</split:id><split:account>{account}</split:account>"
      f"<split:reconciled-state>n</split:reconciled-state><split:value>{sign}1/3</split:value>"
      f"<split:quantity>{sign}1/{quantity}</split:quantity></trn:split>"
    )

  xml = (
    f"<gnc-v2 {ns}><gnc:book><book:id>exact-fraction-check</book:id>"
    "<gnc:template-transactions><gnc:transaction/></gnc:template-transactions>"
    "<gnc:account><act:id>a</act:id><act:name>Part</act:name><act:type>ASSET</act:type>"
    f"<act:commodity>{units}</act:commodity></gnc:account>"
    "<gnc:account><act:id>b</act:id><act:name>Offset</act:name><act:type>EQUITY</act:type>"
    f"<act:commodity>{units}</act:commodity></gnc:account>"
    f"<gnc:transaction><trn:id>fraction</trn:id><trn:currency>{currency}</trn:currency>"
    "<trn:date-posted><ts:date>2026-01-01 12:00:00 +0000</ts:date></trn:date-posted>"
    f"<trn:splits>{part('one', 'a', '', 7)}{part('two', 'b', '-', 11)}</trn:splits>"
    "</gnc:transaction></gnc:book></gnc-v2>"
  ).encode()
  preview = peer.upload(gzip.compress(xml))
  assert preview["unsupported"]["template-transactions"] == 1
  assert not preview["issues"], preview["issues"]
  book = peer.commit(preview, json={"rates": {"fraction": "1"}})["book_id"]
  path = f"/imports/gnucash/{preview['id']}/commit"
  headers = {"Idempotency-Key": "reuse-rates"}
  assert peer.submit(path, headers=headers)["book_id"] == book
  peer.post(path, {"rates": {}}, headers=headers, status=409)
  docs = peer.get(f"/books/{book}/transactions")["rows"]
  assert len(docs) == 1 and docs[0]["external_guid"] == "fraction"
  rows = peer.get(
    f"/books/{book}/ledgers/trial-balance", params={"quantity": True, "end": "2026-01-31"}
  )["rows"]
  assert {r["external_guid"]: (r["closing"], r["quantity"]["closing"]) for r in rows} == {
    "a": ("1/3", "1/7"),
    "b": ("-1/3", "-1/11"),
  }
  print("不可整除的本位币和计量份额精确保留，模板交易只计数")


def attacks(peer, raw: bytes):
  edited = raw.replace(
    b'<split:account type="guid">', b'<split:account type="guid">bad-', 1
  )
  # Use a new source identity so a posted GUID conflict cannot mask reference validation.
  unique = edited.replace(
    b"f70b5dc6711143939c0dd7ae25e2e773", b"a70b5dc6711143939c0dd7ae25e2e773"
  )
  preview = peer.upload(unique)
  assert any(it["message"] == "unknown account GUID" for it in preview["issues"])
  before = len(peer.get("/books"))
  failed = peer.commit(preview, status="failed")
  assert any(it["message"] == "unknown account GUID" for it in failed["issues"])
  assert peer.commit(preview, status="failed")["job_id"] == failed["job_id"]
  path = f"/imports/gnucash/{preview['id']}/retry"
  retry = peer.submit(path, headers={"Idempotency-Key": "retry-invalid-import"})
  assert retry["job_id"] != failed["job_id"]
  assert peer.wait_import(retry, status="failed")["issues"] == failed["issues"]
  assert peer.submit(path, headers={"Idempotency-Key": "retry-invalid-import"}) == retry
  assert len(peer.get("/books")) == before
  payload = (
    b'<!DOCTYPE gnc-v2 [<!ENTITY a "abc"><!ENTITY b "&a;&a;&a;">]><gnc-v2>&b;</gnc-v2>'
  )
  assert peer.upload(payload, status="failed")["issues"][0]["field"] == "file"
  stream = BytesIO()
  with gzip.GzipFile(fileobj=stream, mode="wb") as payload:
    payload.write(b"<gnc-v2>")
    chunk = b" " * (64 * 1024)
    for _ in range(2048):
      payload.write(chunk)
    payload.write(b"</gnc-v2>")
  oversized = stream.getvalue()
  assert peer.upload(oversized, status="failed")["issues"][0]["field"] == "file"
  changed = raw.replace(b"Closing Txn", b"Changed Txn", 1)
  conflict = peer.upload(changed)
  assert any(
    item["message"] == "posted source GUID has changed" for item in conflict["issues"]
  )
  assert peer.commit(conflict, status="failed")["issues"]
  print("DTD 与超大 gzip 拒绝，缺失引用与已记账 GUID 内容冲突均回滚")


def cash_classification(peer):
  book = add_book(peer, "收款扣费与代扣个税", "small-enterprise-cn")
  base = f"/books/{book}"
  accounts = peer.accounts(base)
  bank, income, expense, payroll, tax = (
    accounts[key] for key in ("1002", "5001", "5602", "2211", "2221")
  )
  unused = peer.post(
    base + "/accounts", {"code": "9999", "name": "预备账户", "category": "asset"}
  )["id"]
  for flag in (True, False):
    assert (
      peer.call("PATCH", f"{base}/accounts/{unused}", json={"cash": flag}).json()["cash"]
      == flag
    )
  voucher = partial(write_voucher, peer, book)
  receipt = voucher(
    at(1, 2),
    debit(bank, 100, cash_flow="sales"),
    credit(bank, 1, cash_flow="other-operating-out"),
    credit(income, 100, cash_flow="other-operating-in"),
    debit(expense, 1),
  )
  wages = voucher(
    at(1, 3), debit(payroll, 100), credit(bank, 90, cash_flow="wages"), credit(tax, 10)
  )
  voucher(at(1, 4), debit(tax, 10), credit(bank, 10, cash_flow="tax"))
  peer.call("PATCH", f"{base}/accounts/{bank}", json={"cash": False}, status=409)
  path = f"{base}/reports/{peer.definitions(base)['cash-flow']}"
  params = {"period": "2026-01"}
  before = peer.get(path, params=params)
  expected = {"1": 100, "2": 0, "4": 90, "5": 10, "6": 1, "20": -1, "22": -1}
  check_report(before, expected)
  transfer = peer.post(
    f"{base}/periods/2026-01/profit-transfer", {"account_id": accounts["3104"]}
  )
  peer.post(f"{base}/transactions/{transfer['id']}/post")
  peer.post(f"{base}/periods/2026-01/close", {"reason": "月结"})
  issued = peer.post(path + "/issue", params=params)
  frozen_path = f"{base}/issued-reports/{issued['id']}"
  frozen = peer.get(frozen_path)
  postings = f"{base}/transactions/{receipt['id']}/postings"
  wrong = f"{postings}/{wages['lines'][0]['id']}/cash-flow"
  peer.post(wrong, {"cash_flow": "other-operating-in", "reason": "错误凭证"}, status=404)
  posting = receipt["lines"][0]["id"]
  classify = f"{postings}/{posting}/cash-flow"
  body = {"cash_flow": "other-operating-in", "reason": "补正历史分类", "actor": "会计"}
  changed = peer.post(classify, body)
  assert (
    changed["history"][0]["previous"] == "sales"
    and changed["history"][0]["actor"] == "会计"
  )
  assert peer.post(classify, body) == changed
  updated = peer.get(path, params=params)
  expected.update({"1": 0, "2": 100})
  check_report(updated, expected)
  trace = peer.get(path, params={**params, "trace": True})
  assert updated["rows"] == trace["rows"]
  assert trace["trace"]["2"][0]["posting_id"] == posting
  assert {key: trace["trace"]["4"][0][key] for key in ("posting_id", "amount")} == {
    "posting_id": wages["lines"][1]["id"],
    "amount": "90",
  }
  peer.post(f"{base}/periods/2026-01/rebuild-summary")
  assert peer.get(path, params=params)["rows"] == updated["rows"]
  assert peer.get(frozen_path) == frozen
  cleared = peer.post(classify, {"cash_flow": None, "reason": "清除误分类"})
  assert len(cleared["history"]) == 2 and cleared["cash_flow"] is None
  assert peer.get(frozen_path) == frozen
  print("收款扣手续费、发薪代扣税、闭期分类留痕、定稿冻结和现金标记保护通过")


def verify(origin: str, fixtures: Path) -> None:
  if not __debug__:
    raise RuntimeError("Run without -O to enable accounting assertions")
  if not (fixtures / "xml-datafile.gnucash").is_file():
    raise FileNotFoundError(
      "Expected the GnuCash xml-datafile.gnucash sample. Use pdm run test:accounting."
    )
  peer = Peer(origin)
  with peer.client:
    with httpx.Client(base_url=origin, trust_env=False) as unauthenticated:
      assert unauthenticated.get(PREFIX + "/templates").status_code == 401
    imported_book, evidence, xml = sample_checks(peer, fixtures)
    imported_checks(peer, imported_book, evidence)
    general = annual_checks(peer, evidence)
    properties(peer, general)
    attacks(peer, xml)
    fractional_and_template(peer)
    cash_classification(peer)
    count, longest = len(peer.admission_seconds), max(peer.admission_seconds)
    print(f"{count} 次本机导入受理，最长 {longest:.3f} 秒")


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("origin")
  parser.add_argument("fixtures", type=Path)
  args = parser.parse_args()
  verify(args.origin, args.fixtures)


if __name__ == "__main__":
  main()
