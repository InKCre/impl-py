from unittest.mock import AsyncMock
import uuid

import fastapi
import pydantic
import pytest

from app.business.sink import MCPSink, SinkManager


@pytest.mark.database
def test_sink_config_updates_one_snapshot_and_only_publishes_valid_changes(
  async_runner, monkeypatch, sql_reads
):
  monkeypatch.setattr(SinkManager, "_running", {})
  monkeypatch.setattr(SinkManager, "_locks", {})

  async def scenario():
    await SinkManager.sync_sink_types()
    sink = await SinkManager.create("core.mcp.v1", config={"pat": "initial"})
    assert sink.id is not None
    running = MCPSink(sink)
    SinkManager._running[running.id] = running
    try:
      sql_reads.clear()
      changed = await SinkManager.update_config(sink.id, {"pat": "new"})
      assert len(sql_reads) == 1
      assert changed.config == {"pat": "new", "extensions": {}}
      with pytest.raises(pydantic.ValidationError):
        await SinkManager.update_config(sink.id, {"pat": ""})
      assert running.id == sink.id
      assert running.config.pat == "new"
      assert (await SinkManager.get(sink.id)).config == changed.config
    finally:
      del SinkManager._running[sink.id]
      await SinkManager.delete(sink.id)

  async_runner.run(scenario())


@pytest.mark.database
def test_sink_restore_cannot_reenable_a_sink_disabled_after_discovery(
  async_runner, monkeypatch
):
  app, peer = fastapi.FastAPI(), uuid.uuid4()
  monkeypatch.setattr(SinkManager, "_app", app)
  monkeypatch.setattr(SinkManager, "_running", {})
  monkeypatch.setattr(SinkManager, "_locks", {})
  monkeypatch.setattr(MCPSink, "on_start", AsyncMock())
  monkeypatch.setattr(MCPSink, "on_close", AsyncMock())

  async def scenario():
    await SinkManager.sync_sink_types()
    sink = await SinkManager.create("core.mcp.v1", config={"pat": "initial"})
    assert sink.id is not None
    try:
      old = await SinkManager.enable(sink.id, peer)
      monkeypatch.setattr(SinkManager, "list", AsyncMock(return_value=(old,)))
      await SinkManager.shutdown()
      await SinkManager.startup(app, peer)
      running = SinkManager.get_running(sink.id)
      assert running is not None and running.id == sink.id
      await SinkManager.disable(sink.id, peer)
      await SinkManager.startup(app, peer)
      assert SinkManager.get_running(sink.id) is None
      assert peer not in (await SinkManager.get(sink.id)).enabled
    finally:
      await SinkManager.disable(sink.id, peer)
      await SinkManager.delete(sink.id)

  async_runner.run(scenario())
