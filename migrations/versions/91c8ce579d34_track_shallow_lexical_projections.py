"""Distinguish newly indexed media from an already attempted extraction."""

from alembic import op
import sqlalchemy as sa


revision = "91c8ce579d34"
down_revision = "b59a17259db2"


def upgrade() -> None:
  # Existing rows have no proof of a shallow read. Do not initiate a paid backfill.
  op.add_column(
    "block_lexical_records",
    sa.Column("shallow_projection_at", sa.TIMESTAMP(timezone=True), nullable=True),
    schema="inkcre",
  )


def downgrade() -> None:
  op.drop_column("block_lexical_records", "shallow_projection_at", schema="inkcre")
