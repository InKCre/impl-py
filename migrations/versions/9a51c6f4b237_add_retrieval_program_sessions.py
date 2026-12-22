"""Persist versioned Monty retrieval sessions."""

from alembic import op
import sqlalchemy as sa

revision = "9a51c6f4b237"
down_revision = "7d3c1fb0a286"
branch_labels = None
depends_on = None
SCHEMA = "inkcre_core"


def upgrade() -> None:
  op.execute(sa.schema.CreateSchema(SCHEMA))
  op.create_table(
    "retrieval_program_sessions",
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("version", sa.String(), nullable=False),
    sa.Column("turn", sa.Integer(), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("projection_data", sa.LargeBinary(), nullable=False),
    sa.Column("snapshot", sa.LargeBinary(), nullable=False),
    schema=SCHEMA,
  )
  op.create_index(
    "ix_retrieval_program_sessions_expires_at", "retrieval_program_sessions", ["expires_at"], schema=SCHEMA
  )


def downgrade() -> None:
  op.drop_table("retrieval_program_sessions", schema=SCHEMA)
  op.execute(sa.schema.DropSchema(SCHEMA))
