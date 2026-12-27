"""Reserve metered AI costs before dispatch, without storing customer content."""

from alembic import op
import sqlalchemy as sa

from inkcre_core.database_contract import INTERNAL_SCHEMA

revision = "1ba642a7980c"
down_revision = "9a51c6f4b237"
branch_labels = None
depends_on = None


def upgrade() -> None:
  op.create_table(
    "ai_cost_reservations",
    sa.Column("attempt", sa.Uuid(), primary_key=True),
    sa.Column("account", sa.Text(), nullable=False),
    sa.Column("period", sa.Date(), nullable=False),
    sa.Column("purpose", sa.Text(), nullable=False),
    sa.Column("tariff", sa.Text(), nullable=False),
    sa.Column("reserved_nusd", sa.BigInteger(), nullable=False),
    sa.Column("settled_nusd", sa.BigInteger()),
    sa.Column("input_tokens", sa.BigInteger()),
    sa.Column(
      "created_at",
      sa.DateTime(timezone=True),
      nullable=False,
      server_default=sa.text("statement_timestamp()"),
    ),
    sa.CheckConstraint("reserved_nusd > 0"),
    sa.CheckConstraint("settled_nusd > 0 AND input_tokens > 0"),
    sa.CheckConstraint("(settled_nusd IS NULL) = (input_tokens IS NULL)"),
    schema=INTERNAL_SCHEMA,
  )
  op.create_index(
    "ix_ai_cost_account_period",
    "ai_cost_reservations",
    ["account", "period"],
    schema=INTERNAL_SCHEMA,
  )


def downgrade() -> None:
  op.drop_table("ai_cost_reservations", schema=INTERNAL_SCHEMA)
