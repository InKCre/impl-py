"""Join the independent feature-binding fix and file content index."""

from collections.abc import Sequence


revision: str = "04647025001d"
down_revision: str | Sequence[str] | None = ("31284f85c9aa", "a2972297d020")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  pass


def downgrade() -> None:
  pass
