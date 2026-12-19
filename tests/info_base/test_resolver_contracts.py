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
