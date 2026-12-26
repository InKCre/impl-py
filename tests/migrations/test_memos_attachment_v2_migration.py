"""Memos migration round trips in their own historical PostgreSQL database."""

from tests.database import read_relations


import asyncio
import datetime
import json

from alembic import command
import pytest
import sqlalchemy
import sqlmodel
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from inkcre_core import Core
from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.storage import StorageBlobModel
from extensions.memos import Extension
from extensions.memos.family import AttachmentApplicationService, CanonicalAttachment


pytestmark = pytest.mark.database

V1 = "extensions.memos.attachment.v1"
V2 = "extensions.memos.attachment.v2"
ATTACHMENT_REVISION = "e1f4a5b6c7d8"
PREVIOUS_REVISION = "d0e3f4a5b6c7"


_HISTORICAL_BLOCKS = sqlalchemy.Table(
  "blocks",
  sqlalchemy.MetaData(),
  sqlalchemy.Column("id", sqlalchemy.Integer, primary_key=True),
  sqlalchemy.Column("resolver", sqlalchemy.Text),
  sqlalchemy.Column("content", sqlalchemy.Text),
  sqlalchemy.Column("storage", sqlalchemy.Integer),
  sqlalchemy.Column("created_at", sqlalchemy.DateTime(timezone=True)),
  sqlalchemy.Column("updated_at", sqlalchemy.DateTime(timezone=True)),
  schema="inkcre",
)


def _insert_historical_block(db, resolver, content, storage=None) -> int:
  return db.execute(
    _HISTORICAL_BLOCKS.insert()
    .values(resolver=resolver, content=content, storage=storage)
    .returning(_HISTORICAL_BLOCKS.c.id)
  ).scalar_one()


def _read_historical_block(block_id, db):
  return db.execute(
    _HISTORICAL_BLOCKS.select().where(_HISTORICAL_BLOCKS.c.id == block_id)
  ).one_or_none()


@pytest.fixture
def attachment_database(historical_database):
  config, database_url = historical_database
  engine = sqlalchemy.create_engine(database_url, poolclass=NullPool)
  async_engine = create_async_engine(database_url, poolclass=NullPool)
  core = Core(async_engine)
  try:
    command.upgrade(config, ATTACHMENT_REVISION)
    with engine.begin() as connection:
      connection.execute(
        sqlalchemy.text(
          "INSERT INTO inkcre.storage_types (id, description, config_schema) "
          "VALUES ('postgresql_binary', 'Migration fixture', '{}'::jsonb)"
        )
      )
      connection.execute(
        sqlalchemy.text(
          "INSERT INTO inkcre.storages (id, type, config) "
          "VALUES (-4, 'postgresql_binary', '{}'::jsonb)"
        )
      )
    with core.bind():
      yield config, engine
  finally:
    asyncio.run(core.aclose())
    engine.dispose()
    asyncio.run(async_engine.dispose())


def test_seeded_v1_upgrade_and_downgrade_preserve_identity_blob_and_owner_slot(
  attachment_database,
):
  config, engine = attachment_database
  command.downgrade(config, PREVIOUS_REVISION)

  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    blob = StorageBlobModel(data=b"migration bytes")
    db_session.add(blob)
    db_session.flush()
    memo_id = _insert_historical_block(db_session, "extensions.memos.memo.v1", "{}")
    canonical_v1 = {
      "filename": "migration.png",
      "media_type": "image/png",
      "size": len(blob.data),
      "created_at": "2026-08-01T08:00:00Z",
      "blob_id": str(blob.id),
    }
    attachment_id = _insert_historical_block(
      db_session, V1, json.dumps(canonical_v1, separators=(",", ":")), -4
    )
    relation = RelationModel(
      from_block_id=memo_id,
      to_block_id=attachment_id,
      content="attachment:0",
    )
    db_session.add(relation)
    db_session.commit()
    blob_id = blob.id

  command.upgrade(config, ATTACHMENT_REVISION)
  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    metadata = _read_historical_block(attachment_id, db_session)
    assert metadata is not None
    assert metadata.resolver == V2
    assert metadata.storage is None
    canonical = CanonicalAttachment.from_block_content(metadata.content)
    assert canonical.filename == "migration.png"
    content_relations = read_relations(
      attachment_id,
      include_in=False,
      include_out=True,
      content="content",
      db_session=db_session,
    )
    assert len(content_relations) == 1
    semantic_id = content_relations[0].to_block_id
    semantic = _read_historical_block(semantic_id, db_session)
    assert semantic is not None
    assert semantic.resolver == "core.image.v1"
    assert semantic.storage == -4
    assert PostgreSQLBlobPointer.model_validate_json(semantic.content).blob_id == blob_id
    owner = read_relations(
      memo_id,
      include_in=False,
      include_out=True,
      content="attachment:0",
      db_session=db_session,
    )
    assert [(item.from_block_id, item.to_block_id) for item in owner] == [
      (memo_id, attachment_id)
    ]

  command.downgrade(config, PREVIOUS_REVISION)
  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    metadata = _read_historical_block(attachment_id, db_session)
    assert metadata is not None
    assert metadata.resolver == V1
    assert metadata.storage == -4
    restored = json.loads(metadata.content)
    assert restored["blob_id"] == str(blob_id)
    assert db_session.get(StorageBlobModel, blob_id).data == b"migration bytes"  # type: ignore[union-attr]
    assert _read_historical_block(semantic_id, db_session) is None
    assert (
      read_relations(
        attachment_id,
        include_in=False,
        include_out=True,
        content="content",
        db_session=db_session,
      )
      == ()
    )
    owner = read_relations(
      memo_id,
      include_in=False,
      include_out=True,
      content="attachment:0",
      db_session=db_session,
    )
    assert [(item.from_block_id, item.to_block_id) for item in owner] == [
      (memo_id, attachment_id)
    ]

  command.upgrade(config, "head")
  with sqlmodel.Session(engine) as db_session:
    for block_id in (memo_id, attachment_id):
      block = db_session.get(BlockModel, block_id)
      assert block is not None and block.file_metadata is None

  Extension._init_resolvers()
  assert asyncio.run(
    AttachmentApplicationService.download(attachment_id, "migration.png")
  ) == ("image/png", b"migration bytes")


def test_failed_downgrade_preserves_shared_semantic_content(attachment_database):
  config, engine = attachment_database

  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    blob = StorageBlobModel(data=b"shared")
    db_session.add(blob)
    db_session.flush()
    semantic_id = _insert_historical_block(
      db_session,
      "core.file.v1",
      PostgreSQLBlobPointer(blob_id=blob.id).model_dump_json(),
      -4,
    )
    canonical = CanonicalAttachment(
      filename="shared.bin",
      media_type="application/octet-stream",
      size=6,
      created_at=datetime.datetime(2026, 8, 1, 8, tzinfo=datetime.UTC),
    )
    metadata_ids = tuple(
      _insert_historical_block(db_session, V2, canonical.to_block_content())
      for _ in range(2)
    )
    for metadata_id in metadata_ids:
      db_session.add(
        RelationModel(from_block_id=metadata_id, to_block_id=semantic_id, content="content")
      )
    db_session.commit()

  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    original_blocks = []
    for block_id in (semantic_id, *metadata_ids):
      block = _read_historical_block(block_id, db_session)
      assert block is not None
      original_blocks.append(block)
    original_relations = [
      relation.model_dump()
      for relation in db_session.exec(
        sqlmodel.select(RelationModel)
        .where(sqlmodel.col(RelationModel.from_block_id).in_(metadata_ids))
        .order_by(sqlmodel.col(RelationModel.id))
      ).all()
    ]

  with pytest.raises(RuntimeError, match="post-upgrade information"):
    command.downgrade(config, PREVIOUS_REVISION)

  with sqlmodel.Session(engine, expire_on_commit=False) as db_session:
    for block_id, original in zip(
      (semantic_id, *metadata_ids), original_blocks, strict=True
    ):
      assert _read_historical_block(block_id, db_session) == original
    assert [
      relation.model_dump()
      for relation in db_session.exec(
        sqlmodel.select(RelationModel)
        .where(sqlmodel.col(RelationModel.from_block_id).in_(metadata_ids))
        .order_by(sqlmodel.col(RelationModel.id))
      ).all()
    ] == original_relations
    persisted_blob = db_session.get(StorageBlobModel, blob.id)
    assert persisted_blob is not None
    assert persisted_blob.data == b"shared"
