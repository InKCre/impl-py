"""Source anchor persistence for ordinary database protocol writes."""

import uuid

import pytest
import sqlalchemy

from tests.database import TEST_ENGINE


@pytest.mark.database
def test_source_insert_binds_one_anchor_and_rollback_removes_both():
  source_type = f"test.anchor.{uuid.uuid4()}"
  with TEST_ENGINE.connect() as connection, connection.begin() as transaction:
    connection.execute(
      sqlalchemy.text(
        "INSERT INTO inkcre.sources_types (id, description) VALUES (:type, 'Test Source')"
      ),
      {"type": source_type},
    )
    source_id = connection.scalar(
      sqlalchemy.text("INSERT INTO inkcre.sources (type) VALUES (:type) RETURNING id"),
      {"type": source_type},
    )
    source_anchor = connection.execute(
      sqlalchemy.text(
        """
        SELECT block.id, block.resolver, block.content::json AS content
        FROM inkcre.sources AS source
        JOIN inkcre.blocks AS block ON block.id = source.block
        WHERE source.id = :id
        """
      ),
      {"id": source_id},
    ).one()
    assert source_anchor.resolver == "core.source.v1"
    assert source_anchor.content == {"id": source_id, "type": source_type, "nickname": None}

    connection.execute(
      sqlalchemy.text(
        """
        INSERT INTO inkcre.sources (id, type) VALUES (:id, :type)
        ON CONFLICT (id) DO NOTHING
        """
      ),
      {"id": source_id, "type": source_type},
    )
    anchors = connection.scalars(
      sqlalchemy.text(
        """
        SELECT id FROM inkcre.blocks
        WHERE resolver = 'core.source.v1' AND content::json ->> 'type' = :type
        """
      ),
      {"type": source_type},
    ).all()
    assert anchors == [source_anchor.id]
    transaction.rollback()

  with TEST_ENGINE.connect() as connection:
    assert (
      connection.scalar(
        sqlalchemy.text("SELECT id FROM inkcre.sources WHERE id = :id"),
        {"id": source_id},
      )
      is None
    )
    assert (
      connection.scalar(
        sqlalchemy.text("SELECT id FROM inkcre.blocks WHERE id = :id"),
        {"id": source_anchor.id},
      )
      is None
    )
