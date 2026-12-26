"""A plugin's type arguments drive both static types and its published models."""

from typing import assert_type

import pytest
from pydantic import BaseModel

from app.business.extension import ExtensionBase
from tests.extensions.runtime_support import _TestActiveModel


@pytest.mark.anyio
async def test_typed_and_legacy_extensions_load_the_same_config_and_state():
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

    state = assert_type(await Typed.get_state_async(), State)
    assert state == await Legacy.get_state_async() == State(cursor="a")
  finally:
    Typed.unbind()
    Legacy.unbind()


def test_source_command_types_match_legacy_keywords(monkeypatch):
  from extensions.twitter.bookmark import (
    BackfillConfig,
    CollectConfig,
    Source,
    SourceConfig,
  )
  from inkcre_core.business.source import SourceBase, SourceManager

  monkeypatch.setattr(SourceManager, "_SOURCE_CLASSES", {})

  class Legacy(
    SourceBase[SourceConfig],
    collect_config_cls=CollectConfig,
    backfill_config_cls=BackfillConfig,
  ):
    async def collect(self, job, config):
      pass

  legacy, typed = Legacy(1), Source(1)
  collect = assert_type(typed.validate_collect_config({}), CollectConfig)
  backfill = assert_type(typed.validate_backfill_config({}), BackfillConfig)
  assert legacy.validate_collect_config({}) == collect
  assert legacy.validate_backfill_config({}) == backfill
