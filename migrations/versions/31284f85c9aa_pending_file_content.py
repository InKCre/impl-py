"""Keep current file names searchable while content processing is pending."""

from alembic import op
import sqlalchemy as sa


revision = "31284f85c9aa"
down_revision = "d9234cb0e825"


def upgrade() -> None:
  op.add_column(
    "block_lexical_records",
    sa.Column("content_pending_at", sa.TIMESTAMP(timezone=True), nullable=True),
    schema="inkcre",
  )
  # The previous generic file projection only contained MIME and length.
  # Preserve the current label and facts until an enabled indexer replaces them.
  op.execute("""
    UPDATE inkcre.block_lexical_records r SET content_pending_at = r.updated_at
    FROM inkcre.blocks b
    WHERE b.id = r.block AND b.updated_at = r.projected_block_updated_at
      AND b.resolver = 'core.file.v1' AND b.storage IS NOT NULL
  """)
  op.execute("NOTIFY pgrst, 'reload schema'")


def downgrade() -> None:
  op.drop_column("block_lexical_records", "content_pending_at", schema="inkcre")
  op.execute("NOTIFY pgrst, 'reload schema'")
