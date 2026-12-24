"""Accounting through the MCP client, TCP transport and disposable PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
from importlib.metadata import EntryPoint
from io import BytesIO
import json
from pathlib import Path
import socket
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI
import httpx
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from openpyxl import load_workbook  # pyrefly: ignore[untyped-import]
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlmodel import col
import pytest
import uvicorn

from app.access_log import access_log_config
from app.business.extension import EXTENSION_HOST, InstalledExtension
from app.business.extension.state import ExtensionParticipation, ExtensionStore
from app.business.extension_program import downloads
from app.business.sink import MCPSink
from app.core import CORE, CoreMiddleware
from app.middleware import create_peer_jwt
from app.settings import settings
from extensions import accounting
from extensions.accounting.graph import Graph
from inkcre_core.persistence.extension_program import uow
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.business.retrieval_program import close_retrieval_pool
from inkcre_core.schemas.deployment_config import (
  EXTENSION_PROGRAM_RECEIPT_SCHEMA,
  INTERNAL_CONFIG_PREFIX,
  DeploymentConfigModel,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.schemas.peer import CorePeerConfig
from inkcre_core.schemas.sink import SinkModel
from tests.database import TestSession


@pytest.mark.database
def test_accounting_mcp_program(async_runner, monkeypatch, capfd):
  async def journey():
    name = "inkcre/accounting"
    entry = EntryPoint(
      "accounting", "extensions.accounting:Extension", "inkcre.core.extensions"
    )
    assert accounting.__file__ is not None
    distribution = Mock(files=tuple(Path(accounting.__file__).parent.glob("*.py")))
    distribution.locate_file.side_effect = Path
    acquired = Mock(distribution=distribution, entry_point=entry)
    association = Mock(entry_point=entry)
    store = Mock(spec=ExtensionStore, set_participation_enabled=AsyncMock())
    monkeypatch.setattr(EXTENSION_HOST, "store", store)
    monkeypatch.setattr(EXTENSION_HOST, "running", {})
    selection = ExtensionParticipation(
      name=name,
      peer_id=CORE.options.peer_id,
      distribution="python",
      version="0.1.0",
      enabled=True,
    )
    sink_id = uuid4().int % 2**60
    pat = uuid4().hex
    sink = MCPSink(SinkModel(id=sink_id, type="core.mcp.v1", config={"pat": pat}))
    ready = asyncio.Event()

    @asynccontextmanager
    async def lifespan(app):
      with CORE.bind():
        running = await EXTENSION_HOST._start_acquired(
          app, InstalledExtension(name=name), selection, association, acquired
        )
        running.phase = "active"
        await sink.on_start(app)
        try:
          yield
        finally:
          await sink.on_close()
          await EXTENSION_HOST.close_running()
          await close_retrieval_pool()

    class Server(uvicorn.Server):
      async def startup(self, sockets=None):
        await super().startup(sockets)
        ready.set()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(CoreMiddleware, core=CORE)
    server = Server(uvicorn.Config(app, log_config=access_log_config()))
    with socket.socket() as listener:
      listener.bind(("127.0.0.1", 0))
      port = listener.getsockname()[1]
      origin = f"http://127.0.0.1:{port}"
      public = f"http://localhost:{port}"
      rest = f"{origin}/accounting"
      # Use the exact extension router path published by the active runtime.
      task = asyncio.create_task(server.serve(sockets=[listener]))
      try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {pat}"}) as wire:
          async with (
            Client(
              streamable_http_client(f"{origin}/sinks/{sink_id}/mcp", http_client=wire),
              mode="legacy",
            ) as client,
            httpx.AsyncClient() as browser,
          ):
            return await exercise(client, browser, sink, rest, public, monkeypatch, capfd)
      finally:
        server.should_exit = True
        await task

  async_runner.run(journey())


async def exercise(client, browser, sink, rest, public, monkeypatch, capfd):  # noqa: PLR0913
  query_tool = "query_extensions"
  action_tool = "run_extension_action"

  async def query(script, *, error=False):
    result = await client.call_tool(query_tool, {"script": script})
    assert result.is_error == error, result
    return result.structured_content if error else result.structured_content["value"]

  async def action(script, key=None, *, error=False):
    result = await client.call_tool(
      action_tool,
      {"script": script, "idempotency_key": key or uuid4().hex, "summary": "记账验收。"},
    )
    assert result.is_error == error, result
    return result.structured_content if error else result.structured_content["value"]

  def grant(*, write):
    sink.update_config(
      {"pat": sink.config.pat, "extensions": {"inkcre/accounting": {"write": write}}}
    )

  baseline = {tool.name for tool in (await client.list_tools()).tools}
  assert query_tool not in baseline and action_tool not in baseline

  # REST owns setup outside of MCP's allowlist.
  token = create_peer_jwt(settings.jwt_secret)
  response = await browser.post(
    f"{rest}/books",
    headers={"Authorization": f"Bearer {token}"},
    json={
      "name": "MCP 验收",
      "entity": "MCP 验收",
      "base_currency": {"code": "CNY"},
      "template": "small-enterprise-cn",
    },
  )
  assert response.status_code == 200, response.text
  book = response.json()["id"]
  args = {"book": book}
  assert (await query("help()", error=True))["kind"] == "permission_denied"
  grant(write=False)
  tools = {tool.name: tool for tool in (await client.list_tools()).tools}
  assert set(tools) - baseline == {query_tool, action_tool}
  assert (
    len(
      json.dumps(
        [
          tools[key].model_dump(mode="json", by_alias=True)
          for key in (query_tool, action_tool)
        ]
      ).encode()
    )
    < 4096
  )
  assert tools[query_tool].annotations.read_only_hint is True
  assert tools[action_tool].annotations.destructive_hint is True
  assert tools[action_tool].annotations.read_only_hint is False
  assert {"script", "summary", "idempotency_key"} == set(
    tools[action_tool].input_schema["required"]
  )
  assert "accounting" in await query("help()")
  guide = await query('help("accounting")')
  assert "def accounting_accounts(" in guide
  assert "def accounting_post(" not in guide and "```python" not in guide
  assert len(guide) < 6000
  chart = {
    item["code"]: item["id"] for item in await query(f"accounting_accounts({args!r})")
  }
  assert book in {item["id"] for item in await query("accounting_books({})")}
  assert await query(f"accounting_period_status({{**{args!r}, 'period': '2026-12'}})") == {
    "accepts_postings": True,
    "key": "2026-12",
    "closed": False,
    "start": "2026-12-01",
    "end": "2026-12-31",
    "sequences": {},
    "history": [],
  }

  voucher = {
    "book": book,
    "voucher": {
      "date": "2026-12-10",
      "memo": "MCP 验收",
      "lines": [
        {"account_id": chart["1002"], "side": "debit", "value": "9007199254740993.01"},
        {"account_id": chart["5001"], "side": "credit", "value": "9007199254740993.01"},
      ],
    },
  }
  draft = f"accounting_create_draft({voucher!r})"
  script = f"draft = {draft}\naccounting_post({{'book': {book}, 'tx': draft['id']}})"
  assert (await action(script, error=True))["kind"] == "permission_denied"
  assert (await query(draft, error=True))["line"] == 1
  grant(write=True)
  guide = await query('help("accounting")')
  assert "def accounting_post(" in guide and len(guide) < 8000
  assert "The last expression is the script result." in guide
  source = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
  book_line, body = source.split("\n", 1)
  assert book_line == "book = 1"
  example = await action(f"book = {book}\n{body}")
  assert example["state"] == "draft"
  assert [line["base_value"] for line in example["lines"]] == ["1.00", "1.00"]
  removed = {"book": book, "tx": example["id"]}
  assert (await action(f"accounting_delete_draft({removed!r})"))["deleted"] is True
  assert (await query(draft, error=True))["line"] == 1

  # A business error must abort even when the script tries to catch it.
  failed = await action(
    f"draft = {draft}\ntry:\n    accounting_post({{'book': {book}, 'tx': 2147483647}})"
    "\nexcept Exception:\n    pass",
    error=True,
  )
  assert failed["line"] == 3 and "not found" in failed["message"]
  assert (await query(f"accounting_vouchers({args!r})"))["total"] == 0
  failed = await action(script + "\n1 / 0", error=True)
  assert failed["line"] == 3
  assert (await query(f"accounting_vouchers({args!r})"))["total"] == 0
  bad_amount = {
    **voucher,
    "voucher": {
      **voucher["voucher"],
      "lines": [{**line, "value": 1.25} for line in voucher["voucher"]["lines"]],
    },
  }
  rejected = await action(f"accounting_create_draft({bad_amount!r})", error=True)
  assert rejected["kind"] == "function_error" and rejected["line"] == 1
  assert (
    'voucher.lines.0.value: Amounts must be strings such as "12.34"' in rejected["message"]
  )
  assert (await query(f"accounting_vouchers({args!r})"))["total"] == 0

  key = uuid4().hex
  posted, replay = await asyncio.gather(action(script, key), action(script, key))
  assert replay == posted
  assert (
    posted["state"] == "posted"
    and posted["lines"][0]["base_value"] == "9007199254740993.01"
  )
  assert (await action(script + "\nNone", key, error=True))[
    "kind"
  ] == "idempotency_conflict"
  assert (await query(f"accounting_vouchers({args!r})"))["total"] == 1

  # A held book lock ends as a retryable error, and the retry then succeeds.
  held = f"accounting_create_draft({voucher!r})['id']"
  held_key = uuid4().hex
  async with program_transaction(writable=True) as transaction:
    await Graph(transaction.graph).lock(f"book:{book}")
    with monkeypatch.context() as patch:
      patch.setattr(uow, "LOCK_TIMEOUT_MS", 100)
      assert (await action(held, held_key, error=True))["kind"] == "busy"
  removed = {"book": book, "tx": await action(held, held_key)}
  await action(f"accounting_delete_draft({removed!r})")

  receipt_key = (
    f"{INTERNAL_CONFIG_PREFIX}{sink.model.id}:{sha256(key.encode()).hexdigest()}"
  )
  with TestSession() as db, db.begin():
    db.connection().execute(
      update(DeploymentConfigModel)
      .where(col(DeploymentConfigModel.key) == receipt_key)
      .values(created_at=func.now() - timedelta(days=31))
    )
  assert await action("42", key) == await action("42", key) == 42

  balance = await query(f"accounting_balances({args!r})")
  assert (
    next(row for row in balance["rows"] if row["code"] == "1002")["closing"]
    == "9007199254740993.01"
  )
  definition = next(
    item["id"]
    for item in await query(f"accounting_report_definitions({args!r})")
    if item["kind"] == "balance-sheet"
  )
  report = {"book": book, "definition": definition, "period": "2026-12"}
  assert (await query(f"accounting_report({report!r})"))["definition"][
    "kind"
  ] == "balance-sheet"
  xlsx = f"accounting_export({{**{report!r}, 'format': 'xlsx'}})"
  peer_config = AsyncMock(return_value=CorePeerConfig())
  monkeypatch.setattr(PeerManager, "get_current_config_async", peer_config)
  assert "Public HTTP URL" in (await query(xlsx, error=True))["message"]
  peer_config.return_value = CorePeerConfig(http_public_base_url=public)
  refused = await action(xlsx, "export", error=True)
  assert "query_extensions" in refused["message"]
  link = (await query(xlsx))["url"]
  assert link.startswith(public + "/")
  file = await browser.get(link)
  assert file.status_code == 200
  assert (
    file.headers["content-disposition"] == 'attachment; filename="accounting-report.xlsx"'
  )
  workbook = load_workbook(BytesIO(file.content), read_only=True)
  assert "精度说明" in workbook.sheetnames
  workbook.close()
  csv = (await query(f"accounting_export({{**{report!r}, 'format': 'csv'}})"))["url"]
  assert (await browser.get(csv)).headers["content-type"].startswith("text/csv")
  for changed in (
    link + "&format=csv",
    link.replace("file=", "file=a"),
    link.replace("expires=", "expires=1"),
  ):
    assert (await browser.get(changed)).status_code == 404
  access_log = capfd.readouterr().out
  assert "/extension-download HTTP/" in access_log
  assert urlsplit(link).query.split("sig=")[1] not in access_log

  reversed_ = await action(
    f"accounting_reverse({{'book': {book}, 'tx': {posted['id']}, "
    "'body': {'date': '2026-12-10', 'reason': '验收冲销'}})"
  )
  assert reversed_["reverses_id"] == posted["id"]
  assert (await browser.get(link)).content == file.content
  expiry = int(urlsplit(link).query.split("expires=")[1].partition("&")[0])
  with monkeypatch.context() as patch:
    patch.setattr(downloads, "time", Mock(time=lambda: expiry + 1))
    assert (await browser.get(link)).status_code == 404

  # Check the other write operations and discover the posting IDs to settle.
  new_party = {"book": book, "party": {"name": "MCP 往来单位"}}
  party = (await action(f"accounting_create_party({new_party!r})"))["id"]
  response = await browser.post(
    f"{rest}/books/{book}/parties",
    headers={"Authorization": f"Bearer {token}"},
    json=new_party["party"],
  )
  assert response.status_code == 200 and response.json()["id"] == party
  assert party in {row["id"] for row in await query(f"accounting_parties({args!r})")}
  draft_row = await action(draft)
  tx = {"book": book, "tx": draft_row["id"]}
  edited_voucher = {**voucher["voucher"], "memo": "修改草稿"}
  edited = {**tx, "voucher": edited_voucher}
  assert (await action(f"accounting_edit_draft({edited!r})"))["memo"] == "修改草稿"
  assert (await action(f"accounting_delete_draft({tx!r})"))["deleted"] is True

  async def post_pair(debit, credit):
    lines = [
      {
        "account_id": account,
        "side": side,
        "value": "12.34",
        "dimensions": {"party": party} if account == chart["1122"] else {},
      }
      for account, side in ((debit, "debit"), (credit, "credit"))
    ]
    entry = {"book": book, "voucher": {"date": "2026-12-12", "lines": lines}}
    return await action(
      f"v = accounting_create_draft({entry!r})\n"
      f"accounting_post({{'book': {book}, 'tx': v['id']}})"
    )

  invoice = await post_pair(chart["1122"], chart["5001"])
  await post_pair(chart["1002"], chart["1122"])
  invoice_key = {"book": book, "tx": invoice["id"]}
  assert (await query(f"accounting_voucher({invoice_key!r})")) == invoice
  detail = await query(
    f"accounting_detail_ledger({{**{args!r}, 'account': {chart['1122']}}})"
  )
  assert [row["running_balance"] for row in detail["rows"]] == ["12.34", "0"]
  open_query = f"accounting_open_items({args!r})"
  items = (await query(open_query))["rows"]
  assert [row["remaining"] for row in items] == ["12.34", "12.34"]
  settle = {
    "book": book,
    "body": {
      "source_id": items[0]["id"],
      "target_id": items[1]["id"],
      "amount": "12.34",
    },
  }
  settled = await action(f"accounting_settle({settle!r})")
  assert (await query(open_query))["rows"] == []
  revoke = {"book": book, "settlement": settled["id"], "body": {"reason": "撤销测试"}}
  assert (await action(f"accounting_revoke_settlement({revoke!r})"))["revoked"][
    "reason"
  ] == "撤销测试"
  assert len((await query(open_query))["rows"]) == 2

  await EXTENSION_HOST.disable("inkcre/accounting", peer_id=CORE.options.peer_id)
  assert "No active extensions" in await query("help()")
  assert (await query("help('accounting')", error=True))["kind"] == "function_error"
  assert (await action(script, key, error=True))["kind"] == "permission_denied"


@pytest.mark.database
def test_program_query_transaction_is_read_only(async_runner):
  async def attempt_write():
    async with program_transaction(writable=False) as transaction:
      await Graph(transaction.graph).add("party", {"name": "transaction boundary"})

  with pytest.raises(DBAPIError) as caught:
    async_runner.run(attempt_write())
  assert getattr(caught.value.orig, "sqlstate", None) == "25006"


@pytest.mark.database
def test_expired_action_receipts_are_pruned(async_runner):
  limit = 100
  scope = uuid4().hex
  expired = {f"{scope}:old:{index}" for index in range(limit + 2)}
  retained, reused = (f"{scope}:{name}" for name in ("kept", "reused"))
  plain = f"receipt-neighbour-{scope}"
  other_schema = f"{INTERNAL_CONFIG_PREFIX}{scope}:other-schema"
  key = col(DeploymentConfigModel.key)
  protected = {plain, other_schema, INTERNAL_CONFIG_PREFIX + retained}
  statements = []

  def record(_conn, _cursor, statement, _parameters, _context, _executemany):
    statements.append(statement)

  async def scenario():
    async with program_transaction(writable=True) as transaction:
      receipts = transaction.receipts
      assert await receipts.get_receipt(reused) is None
      assert await receipts.get_receipt(retained) == {"stored": True}
      statements.clear()
      await receipts.save_receipt(reused, {"renewed": True})
      assert len(statements) == 1
      assert await receipts.get_receipt(reused) == {"renewed": True}
    with TestSession() as db:
      keys = set(db.scalars(select(key).where(key.contains(scope))))
      assert protected | {INTERNAL_CONFIG_PREFIX + reused} <= keys
      assert len(keys & {INTERNAL_CONFIG_PREFIX + name for name in expired}) == 2
    async with program_transaction(writable=True) as transaction:
      await transaction.receipts.save_receipt(f"{scope}:next", {"stored": True})
    with TestSession() as db:
      assert set(db.scalars(select(key).where(key.contains(scope)))) == protected | {
        INTERNAL_CONFIG_PREFIX + reused,
        f"{INTERNAL_CONFIG_PREFIX}{scope}:next",
      }

  fixtures = [
    (INTERNAL_CONFIG_PREFIX + name, EXTENSION_PROGRAM_RECEIPT_SCHEMA, 31)
    for name in expired | {reused}
  ] + [
    (INTERNAL_CONFIG_PREFIX + retained, EXTENSION_PROGRAM_RECEIPT_SCHEMA, 29),
    (plain, EXTENSION_PROGRAM_RECEIPT_SCHEMA, 400),
    (other_schema, "test.v1", 400),
  ]
  with TestSession() as db, db.begin():
    db.add_all(
      DeploymentConfigModel(
        key=stored_key,
        schema_id=schema,
        value={"stored": True},
        created_at=func.now() - timedelta(days=age),
      )
      for stored_key, schema, age in fixtures
    )
  engine = CORE.engine.sync_engine
  event.listen(engine, "before_cursor_execute", record)
  try:
    async_runner.run(scenario())
  finally:
    event.remove(engine, "before_cursor_execute", record)
    with TestSession() as db, db.begin():
      db.connection().execute(delete(DeploymentConfigModel).where(key.contains(scope)))
