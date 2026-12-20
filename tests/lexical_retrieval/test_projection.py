from inkcre_core.business.info_base.resolver import ResolverManager, TextResolver
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockModel, FileMetadata


def test_index_prefers_filename_and_respects_read_only_projection(
  async_runner, monkeypatch
):
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  class Reader(TextResolver, rso_type="test.original.v1"):
    async def get_text(self, *, context="default", refresh=False, materialize_missing=True):
      assert context == "lexical" and not materialize_missing
      return "text"

    async def get_label(self, *, refresh=False):
      assert self._block.storage is None
      return "label"

  block = BlockModel(id=1, resolver=Reader.__rsotype__, content="data")
  project = LexicalRetrievalManager._project
  assert async_runner.run(project(block, materialize_missing=False)).label == "label"
  block.storage = -4
  block.content = FileMetadata(filename=" file.txt ").wrap("pointer")
  assert async_runner.run(project(block, materialize_missing=False)).label == "file.txt"
