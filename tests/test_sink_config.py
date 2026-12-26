from unittest.mock import AsyncMock
import uuid

import fastapi
import pydantic
import pytest

from app.business.sink import MCPSink, SinkManager


@pytest.mark.database
def test_sink_restores_valid_changes_but_honors_later_disable(async_runner, monkeypatch):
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
      running = SinkManager.get_running(sink.id)
      assert isinstance(running, MCPSink)
      changed = await SinkManager.update_config(sink.id, {"pat": "new"})
      assert changed.config == {"pat": "new", "extensions": {}}
      with pytest.raises(pydantic.ValidationError):
        await SinkManager.update_config(sink.id, {"pat": ""})
      assert running.config.pat == "new"
      assert (await SinkManager.get(sink.id)).config == changed.config
      monkeypatch.setattr(SinkManager, "list", AsyncMock(return_value=(old,)))
      await SinkManager.shutdown()
      await SinkManager.startup(app, peer)
      running = SinkManager.get_running(sink.id)
      assert isinstance(running, MCPSink) and running.config.pat == "new"
      await SinkManager.disable(sink.id, peer)
      await SinkManager.startup(app, peer)
      assert SinkManager.get_running(sink.id) is None
      assert peer not in (await SinkManager.get(sink.id)).enabled
    finally:
      await SinkManager.disable(sink.id, peer)
      await SinkManager.delete(sink.id)

  async_runner.run(scenario())
