"""Retain bounded publication history across runtime instances."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "02eb7591050f"
down_revision = "93e5dab244ce"


def upgrade() -> None:
  op.create_table(
    "publication_snapshots",
    sa.Column("source", sa.Integer(), nullable=False),
    sa.Column("feed", sa.Text(), nullable=False),
    sa.Column("scope", sa.Text(), nullable=False),
    sa.Column("revision", sa.Text(), nullable=False),
    sa.Column("members", JSONB(), nullable=False),
    sa.Column(
      "captured_at",
      sa.TIMESTAMP(timezone=True),
      server_default=sa.func.now(),
      nullable=False,
    ),
    sa.ForeignKeyConstraint(["source"], ["inkcre.blocks.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("source", "feed", "scope", "revision"),
    schema="inkcre_internal",
  )


def downgrade() -> None:
  op.drop_table("publication_snapshots", schema="inkcre_internal")
