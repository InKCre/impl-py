"""Associate optional file metadata with block content."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "108d9c7ef632"
down_revision = "02eb7591050f"


def upgrade() -> None:
  op.add_column(
    "blocks", sa.Column("file_metadata", JSONB(), nullable=True), schema="inkcre"
  )
  op.create_index(
    "blocks_file_origin_idx",
    "blocks",
    [sa.text("(file_metadata ->> 'origin')")],
    schema="inkcre",
    postgresql_where=sa.text("file_metadata IS NOT NULL"),
  )


def downgrade() -> None:
  if op.get_bind().scalar(
    sa.text("SELECT EXISTS (SELECT 1 FROM inkcre.blocks WHERE file_metadata IS NOT NULL)")
  ):
    raise RuntimeError("Preserve file_metadata before downgrading the block schema")
  op.drop_index("blocks_file_origin_idx", table_name="blocks", schema="inkcre")
  op.drop_column("blocks", "file_metadata", schema="inkcre")
