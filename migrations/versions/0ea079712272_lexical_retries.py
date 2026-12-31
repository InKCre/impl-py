"""Defer retries for an unsuccessful lexical projection of one Block version."""

from alembic import op

revision = "0ea079712272"
down_revision = "04647025001d"


def upgrade() -> None:
  op.execute("""
    CREATE TABLE inkcre_internal.lexical_retries (
      block integer PRIMARY KEY REFERENCES inkcre.blocks(id) ON DELETE CASCADE ON UPDATE CASCADE,
      version timestamptz,
      due_at timestamptz NOT NULL
    )
  """)


def downgrade() -> None:
  op.execute("DROP TABLE inkcre_internal.lexical_retries")
