"""Process-local scheduling hints, delivered only after the owning commit."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import chain
from typing import Literal

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState

from inkcre_core.context import Core
from inkcre_core.schemas.ai import EmbeddingProfileModel, AIProviderModel, AIModelModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.cron import CronModel
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.lexical_retrieval import BlockLexicalRecordModel
from inkcre_core.schemas.source import SourceModel


Work = Literal["jobs", "cron", "lexical", "semantic", "peer"]
_MODELS: dict[type, Work] = {
  BlockModel: "lexical",
  SourceModel: "lexical",
  BlockLexicalRecordModel: "semantic",
  RelationModel: "semantic",
  EmbeddingProfileModel: "semantic",
  AIProviderModel: "semantic",
  AIModelModel: "semantic",
  JobModel: "jobs",
  CronModel: "cron",
  DeploymentConfigModel: "cron",
}


@contextmanager
def watch_changes(
  core: Core,
  notify: Callable[[Work], None],
  *,
  activity: Callable[[], None] | None = None,
) -> Generator[None, None, None]:
  """Only business sessions can indicate demand, and only commits change work."""

  previous = core.on_transaction, core.on_database_use
  core.on_transaction = lambda session: _observe(session, notify)
  core.on_database_use = activity
  try:
    yield
  finally:
    core.on_transaction, core.on_database_use = previous


def _observe(session: AsyncSession, notify: Callable[[Work], None]) -> None:
  # SQLAlchemy dispatches async session events on the bound sync_session adapter.
  pending = {}

  def mark(connection, model: type) -> None:
    reason = _MODELS.get(model)
    if reason is not None:
      tx = connection.get_nested_transaction() or connection.get_transaction()
      pending.setdefault(tx, set()).add(reason)

  @event.listens_for(session.sync_session, "after_flush")
  def flushed(target, _context) -> None:
    for row in chain(target.new, target.dirty, target.deleted):
      mark(target, type(row))

  @event.listens_for(session.sync_session, "do_orm_execute")
  def bulk(state: ORMExecuteState) -> None:
    if (state.is_insert or state.is_update or state.is_delete) and state.bind_mapper:
      mark(state.session, state.bind_mapper.class_)

  @event.listens_for(session.sync_session, "after_commit")
  def committed(target) -> None:
    # A released savepoint only informs its parent. Publish at the outer commit.
    nested = target.get_nested_transaction()
    if nested is not None:
      pending.setdefault(nested.parent, set()).update(pending.pop(nested, ()))
    else:
      for work in pending.pop(target.get_transaction(), ()):
        notify(work)

  @event.listens_for(session.sync_session, "after_rollback")
  def rolled_back(target) -> None:
    pending.pop(target.get_nested_transaction() or target.get_transaction(), None)
