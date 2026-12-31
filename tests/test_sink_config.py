import asyncio
from unittest.mock import AsyncMock
import uuid

import fastapi
import pydantic
import pytest

from app.business import inventory
from app.business.sink import MCPSink, SinkManager


@pytest.mark.database
async def test_sink_restores_valid_changes_but_honors_later_disable(monkeypatch):
  app, peer = fastapi.FastAPI(), uuid.uuid4()
  monkeypatch.setattr(SinkManager, "_app", app)
  monkeypatch.setattr(SinkManager, "_running", {})
  monkeypatch.setattr(SinkManager, "_locks", {})

  await SinkManager.sync_sink_types()
  sink = await SinkManager.create("core.mcp.v1", config={"pat": "initial"})
  assert sink.id is not None
  try:
    # Management requests run on different tasks, even for the same sink.
    old = await asyncio.create_task(SinkManager.enable(sink.id, peer))
    running = SinkManager.get_running(sink.id)
    assert isinstance(running, MCPSink)
    changed = await SinkManager.update_config(sink.id, {"pat": "new"})
    assert changed.config == {"pat": "new", "extensions": {}}
    with pytest.raises(pydantic.ValidationError):
      await SinkManager.update_config(sink.id, {"pat": ""})
    assert running.config.pat == "new"
    assert (await SinkManager.get(sink.id)).config == changed.config
    monkeypatch.setattr(
      inventory,
      "sinks",
      AsyncMock(return_value=([inventory.SinkInfo.model_validate(old)], None)),
    )
    await asyncio.create_task(SinkManager.shutdown())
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
