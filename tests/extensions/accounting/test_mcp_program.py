"""Accounting through the MCP client, TCP transport and disposable PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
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
from sqlalchemy.exc import DBAPIError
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
from extensions.accounting.graph import Graph, row_id
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.business.retrieval_program import close_retrieval_pool
from inkcre_core.schemas.sink import SinkModel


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
  assert "def accounting_post(" not in guide
  chart = {
    item["code"]: item["id"] for item in await query(f"accounting_accounts({args!r})")
  }
  assert book in {item["id"] for item in await query("accounting_books({})")}
  assert await query(f"accounting_period_status({{**{args!r}, 'period': '2026-12'}})") == {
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
  assert "def accounting_post(" in await query('help("accounting")')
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
  assert (
    "valid string"
    in (await action(f"accounting_create_draft({bad_amount!r})", error=True))["message"]
  )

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
  monkeypatch.setattr(settings, "mcp_public_base_url", None)
  assert "MCP_PUBLIC_BASE_URL" in (await query(xlsx, error=True))["message"]
  monkeypatch.setattr(settings, "mcp_public_base_url", public)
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
  with CORE.bind():
    async with graph_uow() as uow:
      party = row_id(await Graph(uow).add("party", {"name": "MCP 往来单位"}, book))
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
