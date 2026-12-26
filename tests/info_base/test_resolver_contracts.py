import pytest

from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  ResolverMethodInputError,
  TextResolver,
  register_core_resolvers,
)
from inkcre_core.schemas.info_base.block import BlockModel


async def test_method_contract_follows_loaded_class(monkeypatch):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})
  ResolverManager.register_resolver(TextResolver)
  assert ResolverManager.get_method_contracts(TextResolver.__rsotype__)
  key = "test.reader.v1"

  class First(TextResolver, rso_type=key):
    def read_part(self, *, size: int) -> int:
      return size

  lookup = ResolverManager.get_method_contract
  original = lookup(key, "read_part")
  assert original is not None
  properties = original.input_schema["properties"]
  assert isinstance(properties, dict)
  properties.clear()
  assert original.input_schema == original.input_model.model_json_schema()

  class Second(First, rso_type="test.second.v1"):
    pass

  block = BlockModel(id=1, resolver=Second.__rsotype__, content="")
  with pytest.raises(ResolverMethodInputError):
    await ResolverManager.invoke_method(block, "read_part", {})
  assert await ResolverManager.invoke_method(block, "read_part", {"size": 8}) == 8

  ResolverManager.RESOLVER_CLS.pop(key)

  class Replacement(TextResolver, rso_type=key):
    def read_part(self, *, label: str) -> str:
      return label

  block.resolver = key
  assert await ResolverManager.invoke_method(block, "read_part", {"label": "ok"}) == "ok"


async def test_json_resolvers_keep_inline_and_deferred_read_timing(monkeypatch):
  from typing import assert_type
  from unittest.mock import AsyncMock

  from pydantic import ValidationError

  from extensions.bilibili.resolver import UserResolver
  from extensions.github.resolver import GitHubAccountResolver
  from extensions.github.schema import GitHubAccount

  account = GitHubAccount(
    node_id="1", kind="user", login="sample", url="https://example.org"
  )
  block = BlockModel(id=1, resolver=GitHubAccountResolver.__rsotype__, content="invalid")
  with pytest.raises(ValidationError):
    GitHubAccountResolver(block)
  lazy = UserResolver(
    BlockModel(id=2, resolver=UserResolver.__rsotype__, content="invalid")
  )
  with pytest.raises(ValidationError):
    await lazy.get_solved_content()

  block.content = account.model_dump_json()
  reader = GitHubAccountResolver(block)
  updated = account.model_copy(update={"login": "edited"})
  read = AsyncMock(return_value=updated.model_dump_json().encode())
  monkeypatch.setattr(BlockModel, "get_hydrated_content", read)

  assert assert_type(await reader.get_solved_content(), GitHubAccount) == account
  assert await reader.get_solved_content(refresh=True) == updated
  stored = BlockModel(id=3, resolver=reader.__rsotype__, storage=1, content="pointer")
  assert await GitHubAccountResolver(stored).get_solved_content() == updated


def test_legacy_draft_requires_an_actual_graph_factory(monkeypatch):
  from inkcre_core.business.info_base.resolver import Resolver
  from inkcre_core.business.info_base.resolver.text import TextDraftInput

  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  class ReadOnly(Resolver[str, str], rso_type="test.read.v1"):
    draft_description = "Legacy"
    draft_input_model = TextDraftInput

  class Legacy(ReadOnly, rso_type="test.draft.v1"):
    @classmethod
    def create_graph(cls, input: TextDraftInput):
      return TextResolver.create_graph(input)

  (draft,) = ResolverManager.get_draft_capabilities()
  assert draft.resolver == Legacy.__rsotype__


def test_faithful_text_is_projected_with_typed_options():
  from inkcre_core.business.info_base.resolver.video import VideoFaithfulText

  register_core_resolvers()
  contracts = {
    contract.name: contract
    for contract in ResolverManager.get_method_contracts("core.video.v1")
  }
  assert contracts["get_faithful_text"].input_model().model_dump() == {
    "refresh": False,
    "materialize_missing": True,
    "include_transcript_with_subtitle": False,
  }
  assert "get_faithful_text_channels" in contracts
  assert "prepare_for_interpretation" not in contracts
  assert VideoFaithfulText(subtitle="caption").model_dump(mode="json") == {
    "subtitle": "caption",
    "transcript": None,
    "text": None,
  }
