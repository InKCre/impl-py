"""The file content upgrade preserves existing results and source data."""

from alembic import command
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool


@pytest.mark.database
def test_pending_file_names_survive_upgrade_and_rollback(historical_database):
  config, url = historical_database
  engine = sa.create_engine(url, poolclass=NullPool)
  # An installation with the binding fix can still lack the new file column.
  command.upgrade(config, "a2972297d020")
  with engine.begin() as db:
    db.execute(
      sa.text("""
      INSERT INTO inkcre.storage_types (id, description, config_schema)
      VALUES ('test_files', 'files', '{}'::jsonb)
    """)
    )
    db.execute(
      sa.text("""
      INSERT INTO inkcre.storages (id, type, config) VALUES (9,'test_files','{}'::jsonb)
    """)
    )
    db.execute(
      sa.text("""
      INSERT INTO inkcre.blocks (id,resolver,content,storage) VALUES
        (10,'core.file.v1','pointer',9), (11,'core.text.v1','inline',NULL)
    """)
    )
    db.execute(
      sa.text("""
      INSERT INTO inkcre.block_lexical_records
        (block,label,text,projected_block_updated_at,search_vector)
      SELECT id,'label','facts',updated_at,to_tsvector('simple','facts') FROM inkcre.blocks
    """)
    )
  command.upgrade(config, "head")
  with engine.begin() as db:
    db.execute(
      sa.text("""
      INSERT INTO inkcre_internal.lexical_retries (block,version,due_at)
      SELECT id,updated_at,now()+interval '6 hours' FROM inkcre.blocks WHERE id=10
    """)
    )
  command.downgrade(config, "04647025001d")
  with engine.connect() as db:
    assert (
      db.scalar(sa.text("SELECT to_regclass('inkcre_internal.lexical_retries')")) is None
    )
    assert db.execute(
      sa.text("""
      SELECT block FROM inkcre.block_lexical_records WHERE content_pending_at = updated_at
    """)
    ).scalars().all() == [10]
  command.downgrade(config, "d9234cb0e825")
  with engine.connect() as db:
    assert db.execute(
      sa.text("""
      SELECT content,label,text FROM inkcre.blocks b
      JOIN inkcre.block_lexical_records r ON r.block=b.id ORDER BY b.id
    """)
    ).all() == [("pointer", "label", "facts"), ("inline", "label", "facts")]
