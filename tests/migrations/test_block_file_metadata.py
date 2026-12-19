"""A rollback may only drop unused file metadata."""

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
