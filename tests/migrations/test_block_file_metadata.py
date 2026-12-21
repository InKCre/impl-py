"""File metadata migrations preserve opaque pointers and inline documents."""

import json

from alembic import command
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool


@pytest.mark.database
def test_downgrade_preserves_in_use_file_metadata(historical_database):
  config, url = historical_database
  engine = sa.create_engine(url, poolclass=NullPool)
  command.upgrade(config, "108d9c7ef632")
  with engine.begin() as connection:
    connection.execute(
      sa.text(
        "INSERT INTO inkcre.blocks (resolver, content, file_metadata) "
        """VALUES ('core.text.v1', 'body', '{"filename":"notes.txt"}'::jsonb)"""
      )
    )
  with pytest.raises(RuntimeError, match="Preserve file_metadata"):
    command.downgrade(config, "02eb7591050f")
  with engine.begin() as connection:
    assert (
      connection.scalar(
        sa.text("SELECT file_metadata->>'filename' FROM inkcre.blocks WHERE content='body'")
      )
      == "notes.txt"
    )
    connection.execute(sa.text("DELETE FROM inkcre.blocks WHERE content='body'"))
  command.downgrade(config, "02eb7591050f")
  assert "file_metadata" not in {
    column["name"] for column in sa.inspect(engine).get_columns("blocks", schema="inkcre")
  }


@pytest.mark.database
def test_file_content_round_trip_only_wraps_stored_files(historical_database):
  config, url = historical_database
  engine = sa.create_engine(url, poolclass=NullPool)
  command.upgrade(config, "108d9c7ef632")
  pointer = '{ "blob_id": "4afcbf41-3e14-4b7e-a69b-12a4c85a27d6" }'
  metadata = {"filename": "旧图片.jpg", "origin": "inkcre/memos", "size": 42}
  envelope = {"pointer": pointer, "file_metadata": metadata}
  with engine.begin() as conn:
    conn.execute(
      sa.text(
        "INSERT INTO inkcre.storage_types (id, description, config_schema) "
        "VALUES ('postgresql_binary', 'Migration fixture', '{}'::jsonb)"
      )
    )
    conn.execute(
      sa.text(
        "INSERT INTO inkcre.storages (id, type, config) "
        "VALUES (-4, 'postgresql_binary', '{}'::jsonb)"
      )
    )
    conn.execute(
      sa.text(
        "INSERT INTO inkcre.blocks (id, resolver, storage, content, file_metadata) "
        "VALUES (1, 'core.image.v1', -4, :pointer, CAST(:metadata AS jsonb)), "
        "(2, 'core.file.v1', -4, 'opaque', NULL), "
        "(3, 'core.text.v1', NULL, :inline, NULL), "
        "(4, 'core.text.v1', NULL, 'body', CAST(:metadata AS jsonb))"
      ),
      {
        "pointer": pointer,
        "metadata": json.dumps(metadata),
        "inline": json.dumps(envelope),
      },
    )
  with pytest.raises(RuntimeError, match="inline blocks"):
    command.upgrade(config, "b815c8903e42")
  with engine.begin() as conn:
    conn.execute(sa.text("DELETE FROM inkcre.blocks WHERE id=4"))
    before = conn.execute(
      sa.text("SELECT id, storage, content, file_metadata FROM inkcre.blocks ORDER BY id")
    ).all()
  command.upgrade(config, "b815c8903e42")
  inspector = sa.inspect(engine)
  assert "file_metadata" not in {
    col["name"] for col in inspector.get_columns("blocks", schema="inkcre")
  }
  assert "blocks_file_origin_idx" not in {
    idx["name"] for idx in inspector.get_indexes("blocks", schema="inkcre")
  }
  with engine.connect() as conn:
    rows = conn.scalars(sa.text("SELECT content FROM inkcre.blocks ORDER BY id")).all()
    assert json.loads(rows[0]) == envelope
    assert rows[1:] == ["opaque", json.dumps(envelope)]
  command.downgrade(config, "108d9c7ef632")
  with engine.connect() as conn:
    assert (
      conn.execute(
        sa.text("SELECT id, storage, content, file_metadata FROM inkcre.blocks ORDER BY id")
      ).all()
      == before
    )
