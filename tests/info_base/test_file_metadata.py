import datetime

import pydantic
import pytest

from inkcre_core.schemas.info_base.block import BlockForm, FileMetadata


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


def test_file_metadata_dump_is_compact_with_or_without_metadata():
  text = BlockForm(resolver="core.text.v1", content="text")
  file = BlockForm.model_validate(
    {
      "resolver": "core.file.v1",
      "content": "pointer",
      "file_metadata": {"size": 0, "created_at": "2026-12-19T00:00:00Z"},
    }
  )
  assert "file_metadata" not in text.model_dump(mode="json")
  assert "file_metadata" not in text.model_copy(
    update={"file_metadata": FileMetadata()}
  ).model_dump(mode="json")
  assert file.file_metadata is not None
  assert file.file_metadata.created_at == datetime.datetime(
    2026, 12, 19, tzinfo=datetime.UTC
  )
  assert file.model_dump(mode="json")["file_metadata"] == {
    "size": 0,
    "created_at": "2026-12-19T00:00:00Z",
  }
