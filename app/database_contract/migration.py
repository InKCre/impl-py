from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _repository_script() -> ScriptDirectory:
  return ScriptDirectory.from_config(Config(PROJECT_ROOT / "alembic.ini"))


def get_repository_heads() -> tuple[str, ...]:
  """Return the immutable migration heads recorded by this artifact."""
  return tuple(sorted(_repository_script().get_heads()))


def get_repository_revisions() -> frozenset[str]:
  """Return every migration revision that can converge to an artifact head."""
  return frozenset(revision.revision for revision in _repository_script().walk_revisions())


def migrate(connection: Connection | None = None) -> None:
  """Upgrade the configured database to the artifact's sole head."""
  config = Config(PROJECT_ROOT / "alembic.ini")
  if connection is not None:
    config.attributes["connection"] = connection
  command.upgrade(config, "head")


def is_linear_upgrade(current: str, target: str) -> bool:
  """Only the exact parents of a single, unbranched upgrade are eligible."""
  revisions = _repository_script()
  for step in revisions.walk_revisions(head=target):
    if step.revision == current:
      return True
    if not isinstance(step.down_revision, str) or step.dependencies:
      return False
  return False
