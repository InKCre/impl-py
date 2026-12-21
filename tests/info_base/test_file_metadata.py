import datetime
import json
from unittest.mock import AsyncMock

import pydantic
import pytest

from inkcre_core.business.info_base.resolver import TextResolver
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.info_base.storage.http import HTTPStorage
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.info_base.storage import StorageModel


@pytest.mark.parametrize(
  "value",
  (
    {"size": -1},
    {"size": 1.0},
    {"size": True},
    {"size": "1"},
    {"filename": b"name.txt"},
    {"media_type": 1},
    {"created_at": 1234},
    {"created_at": "12345678900"},
    {"created_at": "2026-12-19"},
    {"origin": False},
    {"content": "unexpected"},
  ),
)
def test_file_metadata_rejects_invalid_types_and_fields(value):
  with pytest.raises(pydantic.ValidationError):
    FileMetadata.model_validate(value)


def test_file_content_round_trips_exact_pointer_and_compact_metadata():
  pointer = '  {"locator": "a/文件 \\n"}  '
  metadata = FileMetadata(
    size=0, created_at=datetime.datetime(2026, 12, 19, tzinfo=datetime.UTC)
  )
  content = metadata.wrap(pointer)
  file = BlockForm(storage=-4, resolver="core.file.v1", content=content)

  assert file.storage_pointer == pointer
  assert file.file_metadata == metadata
  assert file.model_dump(mode="json") == {
    "storage": -4,
    "resolver": "core.file.v1",
    "content": content,
  }
  assert json.loads(content) == {
    "pointer": pointer,
    "file_metadata": {"size": 0, "created_at": "2026-12-19T00:00:00Z"},
  }
  empty = BlockForm(storage=-4, resolver="core.file.v1", content=FileMetadata().wrap(""))
  assert empty.file_metadata == FileMetadata()
  assert empty.storage_pointer == ""


@pytest.mark.parametrize(
  "content",
  (
    "non-JSON pointer",
    '{"blob_id":"d012fd00-5564-462b-a844-181e94a283a5"}',
    '{"pointer":"original","file_metadata":{},"extra":"field"}',
    '{"pointer":"original","file_metadata":null}',
    '{"pointer":1,"file_metadata":{}}',
  ),
)
def test_unwrapped_pointers_keep_original_content(content):
  block = BlockForm(storage=-4, resolver="core.file.v1", content=content)
  assert block.storage_pointer == content
  assert block.file_metadata is None


def test_envelope_like_inline_json_is_untouched(async_runner):
  content = FileMetadata(filename="internal").wrap("ordinary")
  block = BlockModel(resolver="core.text.v1", content=content)
  assert block.storage_pointer == content
  assert block.file_metadata is None
  assert async_runner.run(block.get_hydrated_content()) == content


def test_invalid_file_attributes_do_not_hide_storage_pointer():
  block = BlockForm(
    storage=-4,
    resolver="core.file.v1",
    content='{"pointer":"original","file_metadata":{"size":-1}}',
  )
  assert block.storage_pointer == "original"
  assert block.file_metadata is None


def test_transfer_url_consumes_unwrapped_pointer(async_runner, monkeypatch):
  storage = HTTPStorage(StorageModel(id=-1, type="http", name="HTTP", config={}))
  monkeypatch.setattr(StorageManager, "get_storage_async", AsyncMock(return_value=storage))
  pointer = "https://example.invalid/opaque?location=原件"
  block = BlockModel(
    storage=-1,
    resolver="core.text.v1",
    content=FileMetadata(filename="原件.txt").wrap(pointer),
  )
  assert async_runner.run(TextResolver(block).get_transfer_url()) == pointer
