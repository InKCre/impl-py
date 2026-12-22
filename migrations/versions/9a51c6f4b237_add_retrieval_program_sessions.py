"""Persist versioned Monty retrieval sessions."""

from alembic import op
import sqlalchemy as sa

from inkcre_core.database_contract import INTERNAL_SCHEMA

revision = "9a51c6f4b237"
down_revision = "7d3c1fb0a286"
branch_labels = None
depends_on = None


def upgrade() -> None:
  op.create_table(
    "retrieval_program_sessions",
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("version", sa.String(), nullable=False),
    sa.Column("turn", sa.Integer(), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("projection_data", sa.LargeBinary(), nullable=False),
    sa.Column("snapshot", sa.LargeBinary(), nullable=False),
    schema=INTERNAL_SCHEMA,
  )
  op.create_index(
    "ix_retrieval_program_sessions_expires_at", "retrieval_program_sessions", ["expires_at"], schema=INTERNAL_SCHEMA
  )


def downgrade() -> None:
  op.drop_table("retrieval_program_sessions", schema=INTERNAL_SCHEMA)
