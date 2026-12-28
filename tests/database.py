"""Synchronous test-data setup/readback; never imported by application runtime.

These helpers insert raw rows, including deliberately invalid domain fixtures. Business
behavior must be exercised through the production async services, not these helpers.
"""

from contextlib import contextmanager, nullcontext
from itertools import batched
import os
from collections.abc import Iterable

import sqlalchemy
import sqlmodel
from sqlalchemy.orm import sessionmaker

from app.settings import settings
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.storage import StorageBlobModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.peer import PeerModel
from inkcre_core.schemas.source import SourceModel


TEST_ENGINE = sqlmodel.create_engine(settings.database_url)
TestSession = sessionmaker(TEST_ENGINE, class_=sqlmodel.Session, expire_on_commit=False)


def _fixture_transaction(session: sqlmodel.Session | None):
  return nullcontext(session) if session is not None else TestSession.begin()


def seed_blocks(
  forms: Iterable[BlockForm | str], session: sqlmodel.Session | None = None
) -> tuple[BlockModel, ...]:
  """Insert a batch in order. A string denotes a core text block."""
  rows = tuple(
    BlockModel.from_form(
      BlockForm(resolver="core.text.v1", content=form) if isinstance(form, str) else form
    )
    for form in forms
  )
  with _fixture_transaction(session) as db:
    db.add_all(rows)
    db.flush()
  return rows


def seed_block_ids(
  forms: Iterable[BlockForm | str], session: sqlmodel.Session | None = None
) -> list[int]:
  return [required_id(row.id) for row in seed_blocks(forms, session)]


def seed_block_id(form: BlockForm | str, session: sqlmodel.Session | None = None) -> int:
  return seed_block_ids((form,), session)[0]


def delete_blocks(block_ids: list[int]) -> None:
  with TestSession.begin() as db:
    db.connection().execute(
      sqlmodel.delete(BlockModel).where(sqlmodel.col(BlockModel.id).in_(block_ids))
    )


def read_block(block_id: int, session: sqlmodel.Session | None = None) -> BlockModel | None:
  with _fixture_transaction(session) as db:
    return db.get(BlockModel, block_id)


def seed_relation(
  from_block_id: int,
  to_block_id: int,
  content: str,
  db_session: sqlmodel.Session | None = None,
) -> RelationModel:
  """A caller-owned session assigns IDs to all pending edges at flush or commit."""
  with _fixture_transaction(db_session) as db:
    row = RelationModel(
      from_block_id=from_block_id, to_block_id=to_block_id, content=content
    )
    db.add(row)
    return row


def seed_incomplete_relation(
  from_block_id: int | None,
  to_block_id: int | None,
  content: str,
  db_session: sqlmodel.Session | None = None,
) -> int:
  """Insert a historical NULL endpoint outside the current Relation model."""
  with _fixture_transaction(db_session) as db:
    db.flush()
    insert = (
      sqlmodel.insert(RelationModel)
      .values(from_block_id=from_block_id, to_block_id=to_block_id, content=content)
      .returning(sqlmodel.col(RelationModel.id))
    )
    return required_id(db.connection().scalar(insert))


def read_relations(
  block_id: int,
  include_in: bool = True,
  include_out: bool = True,
  content: str | None = None,
  db_session: sqlmodel.Session | None = None,
) -> tuple[RelationModel, ...]:
  directions = []
  if include_in:
    directions.append(sqlmodel.col(RelationModel.to_block_id) == block_id)
  if include_out:
    directions.append(sqlmodel.col(RelationModel.from_block_id) == block_id)
  if not directions:
    return ()
  statement = sqlmodel.select(RelationModel).where(sqlalchemy.or_(*directions))
  if content is not None:
    statement = statement.where(RelationModel.content == content)
  with _fixture_transaction(db_session) as db:
    return tuple(db.exec(statement).all())


def required_id(value: int | None) -> int:
  assert value is not None
  return value


@contextmanager
def isolated_corpus():
  """A single writer owns this test database. Never follow links to earlier rows."""
  models = JobModel, SourceModel, BlockModel, StorageBlobModel
  with TestSession() as db:
    initial = {model: set(db.exec(sqlmodel.select(model.id))) for model in models}
  try:
    yield
  finally:
    with TestSession.begin() as db:
      for model, existing in initial.items():
        created = set(db.exec(sqlmodel.select(model.id))) - existing
        for ids in batched(created, 10_000):
          db.connection().execute(
            sqlmodel.delete(model).where(sqlmodel.col(model.id).in_(ids))
          )


@contextmanager
def isolated_extension(name: str, *peers: PeerModel):
  """Leave the first selection to the host. Remove Peers before their shared identity."""
  with TestSession.begin() as db:
    assert db.get(ExtensionModel, name) is None
    db.add_all(peers)
  try:
    yield
  finally:
    with TestSession.begin() as db:
      for peer in peers:
        db.delete(peer)
      db.flush()
      if extension := db.get(ExtensionModel, name):
        if extension.state:
          extension.state = {}
          db.flush()
        db.delete(extension)


@contextmanager
def extension_config(name: str, config: dict):
  """Expose a committed test config; preserve other columns and any previous config."""
  if not os.getenv("INKCRE_TEST_DATABASE_URL"):
    raise RuntimeError("Persisted Extension setup requires an explicit test database")
  with TestSession.begin() as db:
    row = db.get(ExtensionModel, name)
    previous = row.config if row else None
    if row is None:
      db.add(ExtensionModel(name=name, config=config))
    else:
      row.config = config
  try:
    yield
  finally:
    with TestSession.begin() as db:
      row = db.get_one(ExtensionModel, name)
      if previous is None:
        db.delete(row)
      else:
        row.config = previous


@contextmanager
def isolated_config(*keys: str):
  """Allow committed config changes and restore just the selected keys."""
  clear = sqlmodel.delete(DeploymentConfigModel).where(
    sqlmodel.col(DeploymentConfigModel.key).in_(keys)
  )
  with TestSession.begin() as db:
    backup = [
      row.model_dump() for key in keys if (row := db.get(DeploymentConfigModel, key))
    ]
    db.connection().execute(clear)
  try:
    yield
  finally:
    with TestSession.begin() as db:
      db.connection().execute(clear)
      db.add_all(DeploymentConfigModel.model_validate(value) for value in backup)
