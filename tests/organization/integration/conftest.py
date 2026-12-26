"""Isolated PostgreSQL data for Organization workflows."""

from contextlib import contextmanager

import pytest

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver.tools import RESOLVER_TOOL
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  RUMINATION_CONFIG_KEY,
  RUMINATION_CONFIG_SCHEMA,
  SUBMIT_GRAPH_TOOL,
)
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  AIModelCapability,
  AIModelModel,
  AIProviderModel,
  ChatCapability,
  OCRCapability,
  TranscriptionCapability,
)
from tests.database import TestSession, isolated_config
from tests.media import media_graph as media_graph

from .media import TEXT_CHAT


@contextmanager
def _agent(
  tools: tuple[str, ...], budget: int, capabilities: tuple[AIModelCapability, ...]
):
  with TestSession() as db:
    provider = AIProviderModel(
      name="Organization test provider",
      dialect="core.alibaba-model-studio.v1",
      config={"api_key": "offline-ai-test-key"},
    )
    db.add(provider)
    db.flush()
    assert provider.id is not None
    model = AIModelModel(
      provider=provider.id,
      native_model_id="offline-media",
      capabilities=capabilities,
    )
    db.add(model)
    db.flush()
    assert model.id is not None
    agent = AgentDefinitionModel(
      name="Organization test Agent",
      model=model.id,
      system_prompt="Record grounded interpretations.",
      tool_choice="auto",
      tools=tools,
      max_model_calls_per_turn=budget,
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
def media_agent(media_graph):
  capabilities = (
    ChatCapability(
      input_modalities=("text", "image", "audio"),
      output_modalities=("text",),
      features=("tool_calling",),
    ),
    TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
    OCRCapability(input_modalities=("image",), output_modalities=("text",)),
  )
  with _agent((RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL), 8, capabilities) as ids:
    yield ids


@pytest.fixture
async def configured_rumination(empty_graph):
  with (
    _agent((DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL), 3, (TEXT_CHAT,)) as (agent, model),
    isolated_config(RUMINATION_CONFIG_KEY),
  ):
    await DeploymentConfigService.replace(
      RUMINATION_CONFIG_KEY, RUMINATION_CONFIG_SCHEMA, {"agent": agent}
    )
    yield model


@pytest.fixture
async def configured_media(media_agent):
  agent, model = media_agent
  await DeploymentConfigService.replace(
    MEDIA_INTERPRETATION_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_SCHEMA,
    {"image_agent": agent, "audio_agent": agent, "video_agent": agent},
  )
  return model
