"""Credentialed real-provider media -> graph -> lexical acceptance."""

import os
from pathlib import Path

import pytest

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.commands import get_related_block
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.resolver.audio import (
  AUDIO_RESOLVER_CONFIG_KEY,
  AUDIO_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.info_base.resolver.image import (
  IMAGE_RESOLVER_CONFIG_KEY,
  IMAGE_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
)
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.organization import SUBMIT_GRAPH_TOOL
from inkcre_core.business.organization_media import (
  MEDIA_INTERPRETATION_CONFIG_KEY,
  MEDIA_INTERPRETATION_CONFIG_SCHEMA,
  interpret_missing_media,
)
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.ai import (
  ChatCapability,
  OCRCapability,
  TranscriptionCapability,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from tests.database import required_id
from tests.media import media_graph as media_graph, store_media

from .prepare_media_assets import prepare_assets


REQUIRED_ENVIRONMENT = (
  "INKCRE_TEST_DATABASE_URL",
  "INKCRE_ACCEPTANCE_AI_API_KEY",
  "INKCRE_ACCEPTANCE_AI_BASE_URL",
  "INKCRE_ACCEPTANCE_MULTIMODAL_MODEL",
)

pytestmark = [
  pytest.mark.acceptance,
  pytest.mark.skipif(
    not all(os.getenv(name) for name in REQUIRED_ENVIRONMENT),
    reason="requires an explicit database and real multimodal Model Studio model",
  ),
]


@pytest.fixture(scope="module")
def assets() -> Path:
  return prepare_assets()


async def _child(block: int, role: str) -> BlockModel:
  related = await get_related_block(block, content=role)
  assert related is not None, (block, role)
  return related


async def _project(block: BlockModel) -> str:
  text = await ResolverManager.get(block).get_text(materialize_missing=False)
  assert text is not None
  return text


async def test_real_multimodal_materialization_interpretation_and_recall(
  assets: Path, media_graph, create_model, seed_record
) -> None:
  model = create_model(
    ChatCapability(
      input_modalities=("text", "image", "audio", "video"),
      output_modalities=("text",),
      features=("tool_calling",),
    ),
    OCRCapability(input_modalities=("image",), output_modalities=("text",)),
    TranscriptionCapability(input_modalities=("audio",), output_modalities=("text",)),
    dialect="core.alibaba-model-studio.v1",
    provider_name="Live Model Studio acceptance",
    native_model_id=os.environ["INKCRE_ACCEPTANCE_MULTIMODAL_MODEL"],
    config={
      "api_key": os.environ["INKCRE_ACCEPTANCE_AI_API_KEY"],
      "base_url": os.environ["INKCRE_ACCEPTANCE_AI_BASE_URL"],
    },
  )
  model_id = required_id(model.id)
  agent = seed_record(
    AgentDefinitionModel(
      name="Live media interpretation acceptance Agent",
      system_prompt=(
        "Inspect the supplied media and call submit_graph exactly once. Create one "
        "core.text.v1 Block whose content is exactly 'international flight-software "
        "collaboration insight', then connect the focal Block to it with an "
        "'interpretation' Relation. In GraphForm, positive IDs reference existing "
        "Blocks and MUST NOT be repeated in graph.blocks; negative IDs declare new "
        "Blocks. Therefore graph.blocks contains only the new Block with id -1, "
        "while the Relation uses the positive focal Block id from the user message "
        "as from_block_id. After a successful Tool result, return done without another "
        "ToolCall."
      ),
      tools=(SUBMIT_GRAPH_TOOL,),
      tool_choice="auto",
      model=model_id,
      max_model_calls_per_turn=2,
    )
  )
  agent_id = required_id(agent.id)

  await DeploymentConfigService.replace(
    IMAGE_RESOLVER_CONFIG_KEY,
    IMAGE_RESOLVER_CONFIG_SCHEMA,
    {"text_model": model_id},
  )
  await DeploymentConfigService.replace(
    AUDIO_RESOLVER_CONFIG_KEY,
    AUDIO_RESOLVER_CONFIG_SCHEMA,
    {"transcript_model": model_id},
  )
  await DeploymentConfigService.replace(
    VIDEO_RESOLVER_CONFIG_KEY,
    VIDEO_RESOLVER_CONFIG_SCHEMA,
    {"text_model": model_id, "transcript_model": model_id},
  )
  await DeploymentConfigService.replace(
    MEDIA_INTERPRETATION_CONFIG_KEY,
    MEDIA_INTERPRETATION_CONFIG_SCHEMA,
    {
      "image_agent": 2**62,
      "audio_agent": 2**62,
      "video_agent": agent_id,
    },
  )

  image = await store_media("core.image.v1", (assets / "nasa-gpm-frame.png").read_bytes())
  audio = await store_media("core.audio.v1", (assets / "nasa-gpm-audio.wav").read_bytes())
  video = await store_media(
    "core.video.v1", (assets / "nasa-gpm-subtitled.mkv").read_bytes()
  )
  assert image.id is not None and audio.id is not None and video.id is not None

  shallow = await LexicalRetrievalManager.maintain(materialize_missing=False)
  assert shallow.failed == shallow.unavailable == 0
  assert await get_related_block(video.id, content="subtitle") is None

  first = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=30, scan_page_size=3)
  )
  assert first.failed == first.unavailable == 0
  channels = (
    (image.id, "text"),
    (audio.id, "transcript"),
    (video.id, "subtitle"),
    (video.id, "text"),
  )
  children = [await _child(*channel) for channel in channels]
  image_text, audio_transcript, video_subtitle, video_text = children
  assert await get_related_block(video.id, content="transcript") is None
  assert "nasa.gov/gpm" in (await _project(image_text)).lower()
  assert "flight software" in (await _project(audio_transcript)).lower()
  assert "flight software" in (await _project(video_subtitle)).lower()

  image_recall = await LexicalRetrievalManager.retrieve_local("nasa.gov/gpm")
  image_recall_ids = {match.block.id for match in image_recall.matches}
  assert image_text.id in image_recall_ids
  assert video_text.id in image_recall_ids
  spoken_recall = await LexicalRetrievalManager.retrieve_local("Tanegashima")
  assert audio_transcript.id in {match.block.id for match in spoken_recall.matches}

  second = await LexicalRetrievalManager.maintain()
  assert second.failed == second.unavailable == 0
  assert [(await _child(*channel)).id for channel in channels] == [
    child.id for child in children
  ]

  report = await interpret_missing_media()
  assert report.selected == 3
  assert report.interpreted == 1
  assert report.unavailable == 2
  interpretation = await _child(video.id, "interpretation")
  assert await _project(interpretation) == (
    "international flight-software collaboration insight"
  )
  indexed = await LexicalRetrievalManager.maintain()
  assert indexed.failed == 0
  interpretation_recall = await LexicalRetrievalManager.retrieve_local(
    "international flight-software collaboration insight"
  )
  assert interpretation_recall.matches[0].block.id == interpretation.id
