"""Process-local scheduling hints, delivered only after the owning commit."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import chain
from typing import Literal

from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from inkcre_core.context import Core
from inkcre_core.schemas.cron import CronModel
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceModel


Work = Literal["jobs", "cron", "lexical", "peer"]
_MODELS: dict[type, Work] = {
  BlockModel: "lexical",
  SourceModel: "lexical",
  JobModel: "jobs",
  CronModel: "cron",
  DeploymentConfigModel: "cron",
}
_HINTS = "inkcre.scheduler.changes"


def _mark(session: Session, model: type) -> None:
  reason = _MODELS.get(model)
  if reason is None:
    return
  tx = session.get_nested_transaction() or session.get_transaction()
  session.info.setdefault(_HINTS, {}).setdefault(tx, set()).add(reason)


def _flushed(session: Session, _context) -> None:
  for row in chain(session.new, session.dirty, session.deleted):
    _mark(session, type(row))


def _bulk(state: ORMExecuteState) -> None:
  if (state.is_insert or state.is_update or state.is_delete) and state.bind_mapper:
    _mark(state.session, state.bind_mapper.class_)


@contextmanager
def watch_changes(
  core: Core, notify: Callable[[Work], None]
) -> Generator[None, None, None]:
  """Scope listeners to this Core. A released savepoint only informs its parent."""
  maker = sessionmaker()

  def committed(session: Session) -> None:
    pending = session.info.get(_HINTS)
    if not pending:
      return
    nested = session.get_nested_transaction()
    if nested is not None:
      pending.setdefault(nested.parent, set()).update(pending.pop(nested, ()))
      return
    for work in pending.pop(session.get_transaction(), ()):
      notify(work)
    session.info.pop(_HINTS, None)

  def rolled_back(session: Session) -> None:
    nested = session.get_nested_transaction()
    if nested is None:
      session.info.pop(_HINTS, None)
    else:
      session.info.get(_HINTS, {}).pop(nested, None)

  event.listen(maker, "after_flush", _flushed)
  event.listen(maker, "do_orm_execute", _bulk)
  event.listen(maker, "after_commit", committed)
  event.listen(maker, "after_rollback", rolled_back)
  previous = core.sessions.kw.get("sync_session_class")
  core.sessions.configure(sync_session_class=maker)
  try:
    yield
  finally:
    core.sessions.configure(sync_session_class=previous)
