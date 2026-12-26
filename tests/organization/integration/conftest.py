"""Isolated PostgreSQL data for media workflows."""

import pytest
import sqlalchemy
import sqlmodel

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.audio import AUDIO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.image import IMAGE_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.resolver.tools import RESOLVER_TOOL
from inkcre_core.business.info_base.resolver.video import VIDEO_RESOLVER_CONFIG_KEY
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  SUBMIT_GRAPH_TOOL,
  register_core_organization_behaviors,
)
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  ChatCapability,
  OCRCapability,
  TranscriptionCapability,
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


@pytest.fixture
def media_agent(media_graph):
  with TestSession() as db:
    provider = AIProviderModel(
      name="Media Interpretation test provider",
      dialect="core.alibaba-model-studio.v1",
      config={"api_key": "offline-ai-test-key"},
    )
    db.add(provider)
    db.flush()
    assert provider.id is not None
    model = AIModelModel(
      provider=provider.id,
      native_model_id="offline-media",
      capabilities=(
        ChatCapability(
          input_modalities=("text", "image", "audio"),
          output_modalities=("text",),
          features=("tool_calling",),
        ),
        TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
        OCRCapability(input_modalities=("image",), output_modalities=("text",)),
      ),
    )
    db.add(model)
    db.flush()
    assert model.id is not None
    agent = AgentDefinitionModel(
      name="Media Interpretation test Agent",
      model=model.id,
      system_prompt="Record grounded media interpretations.",
      tool_choice="auto",
      tools=(RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL),
      max_model_calls_per_turn=8,
    )
    db.add(agent)
    db.commit()
    assert agent.id is not None
  try:
    yield agent.id, model.id
  finally:
    with TestSession() as db:
      db.delete(agent)
      db.flush()
      db.delete(model)
      db.flush()
      db.delete(provider)
      db.commit()


@pytest.fixture
async def configured_media(media_agent):
  agent, model = media_agent
  await DeploymentConfigService.replace(
    MEDIA_INTERPRETATION_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_SCHEMA,
    {"image_agent": agent, "audio_agent": agent, "video_agent": agent},
  )
  return model
