"""Isolated PostgreSQL data for Organization workflows."""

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
  ChatCapability,
  OCRCapability,
  TranscriptionCapability,
)
from tests.database import isolated_config
from tests.media import media_graph as media_graph

from .media import TEXT_CHAT


@pytest.fixture
def create_agent(seed_record, create_model):
  def create(
    tools: tuple[str, ...], budget: int, capabilities: tuple[AIModelCapability, ...]
  ) -> tuple[int, int]:
    model = create_model(
      *capabilities, dialect="core.alibaba-model-studio.v1", native_model_id="offline-media"
    )
    assert model.id is not None
    agent = seed_record(
      AgentDefinitionModel(
        name="Organization test Agent",
        model=model.id,
        system_prompt="Record grounded interpretations.",
        tool_choice="auto",
        tools=tools,
        max_model_calls_per_turn=budget,
      )
    )
    assert agent.id is not None
    return agent.id, model.id

  return create


@pytest.fixture
def media_agent(media_graph, create_agent):
  capabilities = (
    ChatCapability(
      input_modalities=("text", "image", "audio"),
      output_modalities=("text",),
      features=("tool_calling",),
    ),
    TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
    OCRCapability(input_modalities=("image",), output_modalities=("text",)),
  )
  return create_agent((RESOLVER_TOOL, DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL), 8, capabilities)


@pytest.fixture
async def configured_rumination(empty_graph, create_agent):
  agent, model = create_agent((DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL), 3, (TEXT_CHAT,))
  with isolated_config(RUMINATION_CONFIG_KEY):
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
