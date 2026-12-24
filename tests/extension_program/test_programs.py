"""Extension programs through the MCP client, TCP transport and disposable PostgreSQL."""

import asyncio
from datetime import timedelta
from hashlib import sha256
import json
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlmodel import col

from app.business import downloads
from app.business.extension import EXTENSION_HOST
from app.core import CORE
from inkcre_core.persistence.extension_program import uow
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.schemas.deployment_config import (
  EXTENSION_PROGRAM_RECEIPT_SCHEMA,
  INTERNAL_CONFIG_PREFIX,
  DeploymentConfigModel,
)
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.peer import CorePeerConfig
from tests.database import TestSession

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
      assert set(tools[ACTION].input_schema["required"]) == {
        "script",
        "summary",
        "idempotency_key",
      }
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

      key = uuid4().hex
      await mcp.action(add("a"), key)
      await EXTENSION_HOST.disable(NAME, peer_id=CORE.options.peer_id)
      assert "No active extensions" in await mcp.query("help()")
      assert (await mcp.query("help('notes')", error=True))["kind"] == "function_error"
      assert (await mcp.action(add("a"), key, error=True))["kind"] == "permission_denied"

  async_runner.run(journey())


@pytest.mark.database
def test_actions_are_atomic_and_replay_by_key(async_runner, monkeypatch):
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
      assert await saved() == []

      key = uuid4().hex
      first, replay = await asyncio.gather(
        mcp.action(add(mark), key), mcp.action(add(mark), key)
      )
      assert first == replay and await saved() == [mark]
      conflict = await mcp.action(add(mark) + "\nNone", key, error=True)
      assert conflict["kind"] == "idempotency_conflict"

      # A held lock ends as a retryable error, and the retry then succeeds.
      held = uuid4().hex
      async with program_transaction(writable=True) as transaction:
        await transaction.graph.blocks.acquire_transaction_lock(LOCK)
        with monkeypatch.context() as patch:
          patch.setattr(uow, "LOCK_TIMEOUT_MS", 100)
          assert (await mcp.action(add(mark), held, error=True))["kind"] == "busy"
      await mcp.action(add(mark), held)
      assert await saved() == [mark, mark]

      # An expired receipt frees its key.
      receipt = (
        f"{INTERNAL_CONFIG_PREFIX}{mcp.sink.model.id}:{sha256(key.encode()).hexdigest()}"
      )
      with TestSession() as db, db.begin():
        db.connection().execute(
          update(DeploymentConfigModel)
          .where(col(DeploymentConfigModel.key) == receipt)
          .values(created_at=func.now() - timedelta(days=31))
        )
      assert await mcp.action("42", key) == await mcp.action("42", key) == 42

  async_runner.run(journey())


@pytest.mark.database
def test_exports_are_served_by_the_peer(async_runner, monkeypatch, capfd):
  async def journey():
    async with serve_extension(monkeypatch, NAME) as mcp:
      mcp.grant(write=True)
      script = "notes_export({'text': '内容'})"
      refused = await mcp.action(script, error=True)
      assert QUERY in refused["message"]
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
    async with program_transaction(writable=False) as transaction:
      await transaction.graph.blocks.create(BlockForm(resolver=RESOLVER, content="x"))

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
