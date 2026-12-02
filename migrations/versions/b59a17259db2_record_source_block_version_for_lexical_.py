"""Record the Block version used for each lexical projection.

Revision ID: b59a17259db2
Revises: 1b7ce2f8145a
"""

from alembic import op
import sqlalchemy as sa


revision = "b59a17259db2"
down_revision = "1b7ce2f8145a"


def upgrade() -> None:
  # Existing projections cannot prove which Block version was read. Maintenance
  # fills the version as it revisits each record.
  op.add_column(
    "block_lexical_records",
    sa.Column("projected_block_updated_at", sa.TIMESTAMP(timezone=True), nullable=True),
    schema="inkcre",
  )


def downgrade() -> None:
  op.drop_column("block_lexical_records", "projected_block_updated_at", schema="inkcre")
