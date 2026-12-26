"""Isolated PostgreSQL data for media workflows."""

import pytest
import sqlalchemy
import sqlmodel

from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.audio import AUDIO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.image import IMAGE_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.video import VIDEO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.organization import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  register_core_organization_behaviors,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from tests.database import TestSession

CONFIG_KEYS = (
  IMAGE_RESOLVER_CONFIG_KEY,
  AUDIO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_KEY,
)


def _reset_media(db: sqlmodel.Session):
  db.connection().execute(
    sqlalchemy.text(
      "TRUNCATE TABLE inkcre.block_lexical_records, inkcre.jobs, inkcre.crons, "
      "inkcre.relations, inkcre.blocks, inkcre.storage_blobs CASCADE"
    )
  )
  db.connection().execute(
    sqlmodel.delete(DeploymentConfigModel).where(
      sqlmodel.col(DeploymentConfigModel.key).in_(CONFIG_KEYS)
    )
  )


@pytest.fixture
async def media_graph():
  register_core_resolvers()
  register_core_organization_behaviors()
  await StorageManager.setup_builtin_storages_async()
  with TestSession() as db, db.begin():
    backup = [
      row.model_dump() for key in CONFIG_KEYS if (row := db.get(DeploymentConfigModel, key))
    ]
    _reset_media(db)
  try:
    yield
  finally:
    with TestSession() as db, db.begin():
      _reset_media(db)
      db.add_all(DeploymentConfigModel.model_validate(value) for value in backup)
