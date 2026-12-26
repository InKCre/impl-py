import pytest

from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  ResolverMethodInputError,
  TextResolver,
)
from inkcre_core.schemas.info_base.block import BlockModel


def test_method_contract_follows_loaded_class(monkeypatch):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})
  ResolverManager.register_resolver(TextResolver)
  assert ResolverManager.get_method_contracts(TextResolver.__rsotype__)
  key = "test.reader.v1"

  class First(TextResolver, rso_type=key):
    def read_part(self, *, size: int) -> int:
      return size

  lookup = ResolverManager.get_method_contract
  original = lookup(key, "read_part")
  assert original is not None and lookup(key, "read_part") is original
  properties = original.input_schema["properties"]
  assert isinstance(properties, dict)
  properties.clear()
  assert original.input_schema == original.input_model.model_json_schema()

  ResolverManager.RESOLVER_CLS.pop(key)

  class Replacement(TextResolver, rso_type=key):
    def read_part(self, *, label: str) -> str:
      return label

  replaced = lookup(key, "read_part")
  assert replaced is not None and set(replaced.input_model.model_fields) == {"label"}


def test_inherited_reads_share_validation_but_keep_the_resolver_title(
  monkeypatch, async_runner
):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  class Reader:
    def read_part(self, *, size: int) -> int:
      return size

  class First(Reader, TextResolver, rso_type="test.first.v1"):
    pass

  class Second(Reader, TextResolver, rso_type="test.second.v1"):
    pass

  lookup = ResolverManager.get_method_contract
  for name in ("read_part", "get_relations"):
    first, second = lookup(First.__rsotype__, name), lookup(Second.__rsotype__, name)
    assert first is not None and second is not None
    assert first.input_model is second.input_model
    assert first.input_schema["title"] == f"First_{name}_Arguments"
    assert second.input_schema["title"] == f"Second_{name}_Arguments"

  block = BlockModel(id=1, resolver=Second.__rsotype__, content="")
  with pytest.raises(ResolverMethodInputError) as error:
    async_runner.run(ResolverManager.invoke_method(block, "read_part", {}))
  assert error.value.title == "Second_read_part_Arguments"
  assert (
    async_runner.run(ResolverManager.invoke_method(block, "read_part", {"size": 8})) == 8
  )


def test_json_resolvers_keep_inline_and_deferred_read_timing(async_runner, monkeypatch):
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
    async_runner.run(lazy.get_solved_content())

  block.content = account.model_dump_json()
  reader = GitHubAccountResolver(block)
  read = AsyncMock(return_value=account.model_dump_json().encode())
  monkeypatch.setattr(BlockModel, "get_hydrated_content", read)

  async def scenario():
    assert assert_type(await reader.get_solved_content(), GitHubAccount) == account
    read.assert_not_awaited()
    assert await reader.get_solved_content(refresh=True) == account
    read.assert_awaited_once_with(refresh=True)
    stored = BlockModel(id=3, resolver=reader.__rsotype__, storage=1, content="pointer")
    assert await GitHubAccountResolver(stored).get_solved_content() == account
    read.assert_awaited_with(refresh=False)

  async_runner.run(scenario())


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
  assert draft.resolver_cls is Legacy
  assert draft.input_model is TextDraftInput
