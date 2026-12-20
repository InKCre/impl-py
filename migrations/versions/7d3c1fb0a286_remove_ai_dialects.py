"""Use persisted AI dialect IDs without a database catalog."""

from alembic import op

revision = "7d3c1fb0a286"
down_revision = "b815c8903e42"


def upgrade() -> None:
  op.drop_constraint(
    "ai_providers_dialect_fkey", "ai_providers", schema="inkcre", type_="foreignkey"
  )
  op.drop_table("ai_dialects", schema="inkcre")
  op.execute("NOTIFY pgrst, 'reload schema'")


def downgrade() -> None:
  raise RuntimeError(
    "Restore a pre-upgrade backup to recover the deleted AI dialect catalog"
  )
