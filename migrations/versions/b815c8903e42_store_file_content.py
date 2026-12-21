"""Keep a file's opaque storage pointer and metadata in block content."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "b815c8903e42"
down_revision = "108d9c7ef632"


def upgrade() -> None:
  # Only storage-backed blocks have a pointer. Never reinterpret an inline
  # document as a file or silently discard metadata from a custom writer.
  op.execute("LOCK TABLE inkcre.blocks IN SHARE ROW EXCLUSIVE MODE")
  if op.get_bind().scalar(
    sa.text(
      "SELECT EXISTS (SELECT 1 FROM inkcre.blocks "
      "WHERE storage IS NULL AND file_metadata IS NOT NULL)"
    )
  ):
    raise RuntimeError("Resolve inline blocks with file_metadata before migrating")
  op.execute(
    """
    UPDATE inkcre.blocks
    SET content = jsonb_build_object(
      'pointer', content, 'file_metadata', file_metadata
    )::text
    WHERE file_metadata IS NOT NULL
    """
  )
  op.drop_index("blocks_file_origin_idx", table_name="blocks", schema="inkcre")
  op.drop_column("blocks", "file_metadata", schema="inkcre")


def downgrade() -> None:
  op.add_column(
    "blocks", sa.Column("file_metadata", JSONB(), nullable=True), schema="inkcre"
  )
  op.execute(
    """
    WITH files AS (
      SELECT id,
             CASE WHEN pg_input_is_valid(content, 'jsonb') THEN content::jsonb END AS doc
      FROM inkcre.blocks WHERE storage IS NOT NULL
    )
    UPDATE inkcre.blocks b
    SET content = doc->>'pointer', file_metadata = doc->'file_metadata'
    FROM files
    WHERE b.id = files.id AND jsonb_typeof(doc->'pointer') = 'string'
      AND jsonb_typeof(doc->'file_metadata') = 'object'
      AND doc - 'pointer' - 'file_metadata' = '{}'::jsonb
    """
  )
  op.create_index(
    "blocks_file_origin_idx",
    "blocks",
    [sa.text("(file_metadata ->> 'origin')")],
    schema="inkcre",
    postgresql_where=sa.text("file_metadata IS NOT NULL"),
  )
