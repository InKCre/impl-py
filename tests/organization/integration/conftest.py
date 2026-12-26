"""Isolated PostgreSQL data for media workflows."""

import pytest

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver.tools import RESOLVER_TOOL
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  SUBMIT_GRAPH_TOOL,
)
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  ChatCapability,
  OCRCapability,
  TranscriptionCapability,
)
from tests.database import TestSession
from tests.media import media_graph as media_graph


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
