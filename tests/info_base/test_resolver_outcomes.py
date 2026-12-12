import pytest

from inkcre_core.business.info_base.resolver import (
  FileResolver,
  ResolverManager,
  TextResolver,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.schemas.info_base.block import BlockModel


def test_empty_text_is_distinct_from_missing_resolver_and_unsupported_text(async_runner):
  empty = TextResolver(BlockModel(id=1, resolver="core.text.v1", content=""))
  assert async_runner.run(empty.get_text()) == ""

  file = FileResolver(BlockModel(id=2, resolver="core.file.v1", content="ref"))
  with pytest.raises(UnsupportedResolverCapability):
    async_runner.run(file.get_text())

  with pytest.raises(UnknownResolverError):
    ResolverManager.get(BlockModel(id=3, resolver="unknown.v1", content=""))
