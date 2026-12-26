"""A plugin's type arguments drive both static types and its published models."""

from typing import assert_type

from pydantic import BaseModel

from app.business.extension import ExtensionBase
from app.business.sink.mcp import MCPSink, MCPSinkConfig
from inkcre_core.schemas.sink import SinkModel
from tests.extensions.runtime_support import _TestActiveModel


def test_typed_and_legacy_extensions_load_the_same_config_and_state(async_runner):
  class Config(BaseModel):
    port: int

  class State(BaseModel):
    cursor: str

  class Typed(ExtensionBase[Config, State], ext_id="typed"): ...

  class Legacy(
    ExtensionBase[Config], ext_id="legacy", config_cls=Config, state_cls=State
  ): ...

  for plugin in (Typed, Legacy):
    plugin.bind(
      _TestActiveModel(f"inkcre/{plugin.__extid__}", {"port": "8"}, {"cursor": "a"})
    )
  try:
    assert Typed.__configschema__ == Legacy.__configschema__ == Config.model_json_schema()
    config = assert_type(Typed.get_config(), Config)
    assert config == Legacy.config == Config(port=8)

    async def check_state():
      state = assert_type(await Typed.get_state_async(), State)
      assert state == await Legacy.get_state_async() == State(cursor="a")

    async_runner.run(check_state())
  finally:
    Typed.unbind()
    Legacy.unbind()


def test_source_mixin_and_sink_publish_their_typed_config():
  from extensions.rss.atom import Source
  from extensions.rss.schema import FeedCollectJobConfig, FeedSourceConfig

  assert Source.__configschema__ == FeedSourceConfig.model_json_schema()
  assert Source.__collectconfigcls__ is FeedCollectJobConfig
  assert MCPSink.__configschema__ == MCPSinkConfig.model_json_schema()
  sink = MCPSink(SinkModel(id=1, type="core.mcp.v1", config={"pat": "value"}))
  assert assert_type(sink.config, MCPSinkConfig).pat == "value"
