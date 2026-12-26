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
    SinkManager._running[sink.id] = running
    try:
      sql_reads.clear()
      changed = await SinkManager.update_config(sink.id, {"pat": "new"})
      assert len(sql_reads) == 1
      assert changed.config == {"pat": "new", "extensions": {}}
      with pytest.raises(pydantic.ValidationError):
        await SinkManager.update_config(sink.id, {"pat": ""})
      assert running.config.pat == "new"
      assert (await SinkManager.get(sink.id)).config == changed.config
    finally:
      del SinkManager._running[sink.id]
      await SinkManager.delete(sink.id)

  async_runner.run(scenario())
