"""Extension programs through the MCP client, TCP transport and disposable PostgreSQL."""

import json
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from app.business import downloads
from app.business.extension import EXTENSION_HOST
from app.business.extension_program import runner
from app.business.sink import mcp as transport
from app.core import CORE
from inkcre_core.persistence.extension_program import uow
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.peer import CorePeerConfig

from .harness import ACTION, QUERY, serve_extension
from . import notes
from .notes import LOCK, RESOLVER

NAME = "tests/notes"


@pytest.fixture(autouse=True)
def notes_package(monkeypatch):
  # Core loads extensions only from the extensions package.
  monkeypatch.setitem(sys.modules, "extensions.notes", notes)


def add(text: str) -> str:
  return f"notes_add({{'text': {text!r}}})"


def test_extension_sink_requires_an_explicit_block_scope():
  config = {"pat": "test", "extension": NAME}
  for invalid in (
    {},
    {"blocks": None},
    {"blocks": []},
    {"blocks": [True]},
    {"blocks": ["1"]},
    {"blocks": [0]},
    {"blocks": [2**31]},
    {"blocks": [1], "write": 1},
    {"blocks": [1], "extensions": {"inkcre/core": {"write": True}}},
  ):
    with pytest.raises(ValidationError):
      transport.ExtensionMCPConfig.model_validate(config | invalid)
  with pytest.raises(ValidationError):
    transport.MCPSinkConfig.model_validate(config | {"blocks": [1]})


@pytest.mark.database
def test_restricted_grant_never_uses_an_ordinary_program(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, NAME, blocks=[1]) as mcp:
      mcp.grant(write=True)
      assert "No active extensions" in await mcp.query("help()")
      assert "unavailable" in (await mcp.query("notes_texts({})", error=True))["message"]
      assert (await mcp.action(add("x"), error=True))["kind"] == "permission_denied"
      mcp.sink.update_config({**mcp.sink.config.model_dump(), "extension": "inkcre/core"})
      assert "No active extensions" in await mcp.query("help()")
      denied = await mcp.action("core_extract_zip({'file': 1})", error=True)
      assert denied["kind"] == "permission_denied"

  async_runner.run(journey())


@pytest.mark.database
def test_authenticated_program_cannot_inherit_replacement_grants(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      mcp.grant(write=False)

      async def replace_before_admission(*args, **kwargs):
        mcp.sink.update_config({"pat": uuid4().hex, "extensions": {NAME: {"write": True}}})
        return await runner.run_extension_program(*args, **kwargs)

      monkeypatch.setattr(transport, "run_extension_program", replace_before_admission)
      assert (await mcp.action(add("x"), error=True))["kind"] == "permission_denied"

  async_runner.run(journey())


@pytest.mark.database
def test_grants_decide_which_tools_and_functions_are_available(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      baseline = set(await mcp.tools())
      assert not baseline & {QUERY, ACTION}
      assert (await mcp.query("help()", error=True))["kind"] == "permission_denied"

      mcp.grant(write=False)
      tools = await mcp.tools()
      assert set(tools) - baseline == {QUERY, ACTION}
      schemas = [
        tools[key].model_dump(mode="json", by_alias=True) for key in (QUERY, ACTION)
      ]
      assert len(json.dumps(schemas).encode()) < 4096
      assert tools[QUERY].annotations.read_only_hint is True
      assert tools[ACTION].annotations.destructive_hint is True
      assert tools[ACTION].annotations.read_only_hint is False
      assert set(tools[ACTION].input_schema["required"]) == {"script", "summary"}
      assert "notes" in await mcp.query("help()")
      guide = await mcp.query('help("notes")')
      assert "def notes_texts(" in guide
      assert "def notes_add(" not in guide and "Writing notes." not in guide
      assert (await mcp.action(add("a"), error=True))["kind"] == "permission_denied"

      mcp.grant(write=True)
      guide = await mcp.query('help("notes")')
      assert "def notes_add(" in guide and "Writing notes." in guide
      # The read tool stays read-only even with a write grant.
      assert (await mcp.query(add("a"), error=True))["line"] == 1

      await mcp.action(add("a"))
      await EXTENSION_HOST.disable(NAME, peer_id=CORE.options.peer_id)
      assert "No active extensions" in await mcp.query("help()")
      assert (await mcp.query("help('notes')", error=True))["kind"] == "function_error"
      assert (await mcp.action(add("a"), error=True))["kind"] == "permission_denied"

  async_runner.run(journey())


@pytest.mark.database
def test_actions_are_atomic(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      mcp.grant(write=True)
      mark = uuid4().hex

      async def saved():
        return [text for text in await mcp.query("notes_texts({})") if mark in text]

      # A business error must abort even when the script tries to catch it.
      caught = "try:\n    notes_reject({'text': 'x'})\nexcept Exception:\n    pass"
      failed = await mcp.action(f"{add(mark)}\n{caught}", error=True)
      assert failed["line"] == 3 and "rejected x" in failed["message"]
      assert (await mcp.action(f"{add(mark)}\n1 / 0", error=True))["line"] == 2
      failed = await mcp.action(f"{add(mark)}\nnotes_add({{'text': 1}})", error=True)
      assert failed["kind"] == "function_error" and "text: " in failed["message"]
      nested = "v = []\nfor _ in range(80):\n    v = [v]\nv"
      failed = await mcp.action(f"{add(mark)}\n{nested}", error=True)
      assert "nested too deeply" in failed["message"]
      assert await saved() == []

      await mcp.action(add(mark))
      assert await saved() == [mark]

      # A held lock ends as a retryable error, and the retry then succeeds.
      async with program_transaction(writable=True) as graph:
        await graph.blocks.acquire_transaction_lock(LOCK)
        with monkeypatch.context() as patch:
          patch.setattr(uow, "LOCK_TIMEOUT_MS", 100)
          assert (await mcp.action(add(mark), error=True))["kind"] == "busy"
        with monkeypatch.context() as patch:
          patch.setattr(runner, "REQUEST_SECONDS", 0.5)
          failed = await mcp.action(add(mark), error=True)
        assert failed["message"] == "Program request timed out"
      assert await saved() == [mark]
      await mcp.action(add(mark))
      assert await saved() == [mark, mark]

      # A failed commit may still have saved, so the caller is told to check.
      engine = CORE.engine.sync_engine
      lost = Mock(side_effect=OSError)
      event.listen(engine, "commit", lost)
      try:
        failed = await mcp.action(add(mark), error=True)
      finally:
        event.remove(engine, "commit", lost)
      assert lost.called
      assert failed["kind"] == "outcome_unknown"

  async_runner.run(journey())


@pytest.mark.database
def test_exports_are_served_by_the_peer(async_runner, monkeypatch, capfd):
  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      mcp.grant(write=True)
      script = "notes_export({'text': '内容'})"
      configured = mcp.peer_config.return_value
      mcp.peer_config.return_value = CorePeerConfig()
      assert "Public HTTP URL" in (await mcp.query(script, error=True))["message"]
      mcp.peer_config.return_value = configured

      link = await mcp.query(script)
      path, token = link.split("?file=")
      assert path == f"{mcp.public}/downloads"
      # The link does not depend on the Sink that requested it.
      mcp.sink.update_config({"pat": mcp.sink.config.pat})
      file = await mcp.browser.get(link)
      assert file.status_code == 200 and file.text == "内容"
      assert file.headers["content-disposition"] == (
        "attachment; filename*=utf-8''%E7%AC%94%E8%AE%B0.txt"
      )
      assert (await mcp.browser.head(link)).status_code == 200
      for changed in (path, link + "a"):
        assert (await mcp.browser.get(changed)).status_code == 404
      access_log = capfd.readouterr().out
      assert "/downloads HTTP/" in access_log and token not in access_log

      expires = downloads.time.monotonic() + downloads.DOWNLOAD_TTL_SECONDS
      with monkeypatch.context() as patch:
        patch.setattr(downloads, "time", Mock(monotonic=lambda: expires + 1))
        assert (await mcp.browser.get(link)).status_code == 404

      # A script that fails after exporting leaves no file behind.
      mcp.grant(write=False)
      held = len(downloads.DOWNLOADS._files)
      await mcp.query(f"{script}\n1 / 0", error=True)
      assert len(downloads.DOWNLOADS._files) == held

  async_runner.run(journey())


@pytest.mark.database
def test_query_transactions_are_read_only(async_runner):
  async def attempt_write():
    async with program_transaction(writable=False) as graph:
      await graph.blocks.create(BlockForm(resolver=RESOLVER, content="x"))

  with pytest.raises(DBAPIError) as caught:
    async_runner.run(attempt_write())
  assert getattr(caught.value.orig, "sqlstate", None) == "25006"


@pytest.mark.database
def test_extension_traffic_uses_registered_names_for_serial_calls(
  async_runner, monkeypatch
):
  from contextlib import ExitStack
  from itertools import count
  from types import SimpleNamespace

  from inkcre_core.libs.obsrv import database_traffic, telemetry

  events = []
  samples = count(step=10)
  monkeypatch.setattr(database_traffic, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setattr(database_traffic, "_bytes_received", lambda conn: next(samples))
  monkeypatch.setattr(
    database_traffic,
    "_current_runtime",
    lambda: telemetry._Runtime(database_received=Mock()),
  )
  monkeypatch.setattr(
    telemetry,
    "record_event",
    lambda name, attrs, **kw: events.append(attrs) if name == "mcp.tool" else None,
  )

  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      mcp.grant(write=True)
      with ExitStack() as listeners:

        def listen(engine, name, callback):
          event.listen(engine, name, callback)
          listeners.callback(event.remove, engine, name, callback)

        monkeypatch.setattr(database_traffic, "event", SimpleNamespace(listen=listen))
        database_traffic.install_pool_traffic_metrics(CORE.engine.sync_engine)
        await mcp.action(add("private-note") + "\nnotes_texts()\nnotes_texts()")
      assert events[-1]["inkcre.database.functions"] == "notes_texts=2/20,notes_add=1/10"
      assert events[-1]["inkcre.database.received_bytes"] >= 30
      assert "private-note" not in str(events)

  async_runner.run(journey())
