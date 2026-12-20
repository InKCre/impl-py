"""Readers consume stored bodies; the source Peer and original file are unnecessary."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from extensions.local_files.schema import FileMetadata, file_location
from extensions.local_files.resolver import LocalFileResolver
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  register_core_resolvers,
)
from inkcre_core.business.info_base.services import BlockService, RelationService
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions


def test_location_retains_machine_path_without_remote_file_access():
  peer, path = file_location(
    "inkcre-peer-file://a143b185-f43d-47d1-8ef7-1d3857284b01/Users/a/%E4%B8%AD%E6%96%87%20%23%3F.md"
  )
  assert peer == UUID("a143b185-f43d-47d1-8ef7-1d3857284b01")
  assert path == "/Users/a/中文 #?.md"
  for value in [
    "file:///etc/passwd",
    "inkcre-peer-file://unknown/a",
    "inkcre-peer-file://a143b185-f43d-47d1-8ef7-1d3857284b01/a#",
  ]:
    with pytest.raises(ValueError):
      file_location(value)


def test_failed_current_file_keeps_successful_body_readable(monkeypatch, async_runner):
  metadata = FileMetadata(
    location="inkcre-peer-file://a143b185-f43d-47d1-8ef7-1d3857284b01/Users/a/note.docx",
    format="docx",
    available=False,
    observed_at=datetime.datetime.now(datetime.UTC),
    revision={
      "sha256": "a" * 64,
      "extractor": "mac-native-text.v1",
      "extracted_at": datetime.datetime.now(datetime.UTC),
      "scope": "main_document",
    },
    issue="当前原件损坏",
  )
  reader = object.__new__(LocalFileResolver)
  monkeypatch.setattr(
    reader, "get_raw_content", AsyncMock(return_value=metadata.model_dump_json())
  )
  monkeypatch.setattr(
    reader,
    "get_relations",
    AsyncMock(return_value=(SimpleNamespace(content="body", to_=20),)),
  )
  monkeypatch.setattr(
    BlockService,
    "get",
    AsyncMock(
      return_value=SimpleNamespace(
        id=20, resolver="core.text.v1", content="上次成功正文", storage=None
      )
    ),
  )
  text = async_runner.run(reader.get_text(materialize_missing=False))
  assert "上次成功正文" in text and "原件已失效" in text and "不含脚注" in text
  monkeypatch.setattr(reader, "get_relations", AsyncMock(return_value=()))
  with pytest.raises(ValueError, match="正文关系"):
    async_runner.run(reader.get_text())


@pytest.mark.parametrize(
  "resolver,content,expected",
  [
    ("core.markdown.v1", "# 标题\n\n`<node>`", "`<node>`"),
    (
      "core.html.v1",
      '<h1>标题</h1><video src="https://example.org/video">'
      '<track src="https://example.org/captions.vtt"></video>',
      "https://example.org/captions.vtt",
    ),
  ],
)
def test_v2_uses_the_body_format(monkeypatch, async_runner, resolver, content, expected):
  from extensions.local_files.resolver import LocalFileV2Resolver

  register_core_resolvers()
  now = datetime.datetime.now(datetime.UTC)
  metadata = FileMetadata(
    location="inkcre-peer-file://a143b185-f43d-47d1-8ef7-1d3857284b01/Users/a/note.md",
    format="markdown",
    available=True,
    observed_at=now,
  )
  reader = object.__new__(LocalFileV2Resolver)
  monkeypatch.setattr(
    reader, "get_raw_content", AsyncMock(return_value=metadata.model_dump_json())
  )
  monkeypatch.setattr(
    reader,
    "get_relations",
    AsyncMock(return_value=(SimpleNamespace(content="body", to_=20),)),
  )
  block = BlockModel(
    id=20, resolver=resolver, content=content, storage=None, created_at=now, updated_at=now
  )
  monkeypatch.setattr(BlockService, "get", AsyncMock(return_value=block))
  assert expected in async_runner.run(reader.get_text(materialize_missing=False))
  legacy = object.__new__(LocalFileResolver)
  monkeypatch.setattr(legacy, "get_raw_content", reader.get_raw_content)
  monkeypatch.setattr(legacy, "get_relations", reader.get_relations)
  with pytest.raises(ValueError, match="类型不符"):
    async_runner.run(legacy.get_text())


@pytest.fixture(params=["v1", "v2"])
def local_file(request):
  register_core_resolvers()
  now = datetime.datetime.now(datetime.UTC)
  metadata = FileMetadata(
    location="inkcre-peer-file://a143b185-f43d-47d1-8ef7-1d3857284b01/Notes/%E4%B8%AD%20A.txt",
    format="text",
    available=False,
    observed_at=now,
    issue="文件损坏",
    revision={
      "sha256": "a" * 64,
      "extractor": "text",
      "extracted_at": now,
      "scope": "text",
    },
  )
  return BlockForm(
    resolver=f"extensions.local_files.file.{request.param}",
    content=metadata.model_dump_json(),
  )


def test_file_projection_needs_no_neighbors(local_file, monkeypatch, async_runner):
  now = datetime.datetime.now(datetime.UTC)
  root = BlockModel(**local_file.model_dump(), id=17, created_at=now, updated_at=now)
  relations = AsyncMock()
  load = AsyncMock()
  monkeypatch.setattr(RelationService, "get", relations)
  monkeypatch.setattr(BlockService, "get", load)
  with patch.object(
    FileMetadata, "model_validate_json", wraps=FileMetadata.model_validate_json
  ) as decode:
    record = async_runner.run(LexicalRetrievalManager._project(root))
    decode.assert_called_once()
  assert record.label == "本地文件 <中 A.txt>"
  assert record.text == "/Notes/中 A.txt\n原件已失效\n提取失败：文件损坏"
  relations.assert_not_awaited()
  load.assert_not_awaited()


@pytest.mark.database
def test_body_edit_replaces_the_only_hit_without_rewriting_file(local_file, async_runner):
  from tests.database import TestSession, seed_blocks, seed_relation

  old, new = uuid4().hex, uuid4().hex
  with TestSession() as db, db.begin():
    root, body = seed_blocks(
      [local_file, BlockForm(resolver="core.text.v1", content=old)], db
    )
    assert root.id is not None and body.id is not None
    seed_relation(root.id, body.id, "body", db)

  def hits(term):
    result = async_runner.run(LexicalRetrievalManager.retrieve_local(term))
    return [match.block.id for match in result.matches]

  window = LexicalMaintenanceOptions(after_block=min(root.id, body.id) - 1)
  try:
    async_runner.run(LexicalRetrievalManager.maintain(window))
    assert hits(old) == [body.id]
    async_runner.run(BlockService.edit_block(body.id, content=new))
    async_runner.run(LexicalRetrievalManager.maintain(window))
    assert hits(old) == []
    assert hits(new) == [body.id]
    assert new in async_runner.run(ResolverManager.get(root).get_text())
  finally:
    async_runner.run(BlockService.delete(root.id))
    async_runner.run(BlockService.delete(body.id))
