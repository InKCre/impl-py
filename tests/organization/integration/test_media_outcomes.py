"""What the Agent receives and what survives an interpretation attempt."""

import json

import pytest
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.engine import ASYNC_DB_ENGINE
from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.resolver.video import (
  PreparedVideo,
  VideoChannelCoverage,
  VideoFaithfulText,
  VideoResolver,
  VideoTextChannel,
)
from inkcre_core.business.info_base.resolver.video_media import VideoKeyframe
from inkcre_core.business.organization import MediaInterpretationBehaviorResolver as Media
from inkcre_core.business.organization import media_interpretation
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import (
  AssistantMessage,
  AudioContentPart,
  ImageContentPart,
  TextContentPart,
  UserMessage,
)
from inkcre_core.schemas.info_base.block import BlockForm
from tests.agent.runtime import script_model
from tests.database import read_relations, seed_block, seed_relation

from tests.media import store_media
from .media import save_interpretation, use_text_only_model

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("configured_media")]


@pytest.mark.parametrize(
  "resolver,filename,part_type",
  [
    ("core.image.v1", "image.png", ImageContentPart),
    ("core.audio.v1", "audio.wav", AudioContentPart),
  ],
)
async def test_raw_media_is_sent_once_until_recompute(
  monkeypatch, semantic_content_assets, resolver, filename, part_type
):
  data = (semantic_content_assets / filename).read_bytes()
  block = await store_media(resolver, data)
  assert block.id is not None and await Media.can_handle_block(block.id)
  chat = script_model(
    monkeypatch,
    save_interpretation(block.id, "First reading"),
    AssistantMessage(content="Saved."),
    AssistantMessage(content="NO_INTERPRETATION: Nothing more to add."),
  )
  report = await Media.interpret_missing_media()
  assert report.selected == report.interpreted == 1
  async with graph_uow() as uow:
    assert await uow.blocks.find_content(Media.__rsotype__, "") is None
  (edge,) = read_relations(block.id, content="interpretation")
  await Media.interpret_local(block.id)
  await Media.interpret_local(block.id, recompute=True)

  initial, _, revision = chat.await_args_list
  text, part = initial.args[1][-1].content
  assert isinstance(part, part_type) and part.data == data
  context = json.loads(text.text)
  assert context["focal_block"]["resolver"] == resolver
  guidance = " ".join(context["guidance"])
  assert "submit_graph" in guidance and "NO_INTERPRETATION:" in guidance
  assert '"content":"edited"' not in guidance
  updated = json.loads(revision.args[1][-1].content[0].text)
  assert updated["previous_interpretation_block_id"] == edge.to_block_id
  assert '"content":"edited"' in " ".join(updated["guidance"])


@pytest.mark.parametrize("inputs", ["text", "frames", "both"])
async def test_video_channels_preserve_partial_coverage_and_only_send_supported_frames(
  monkeypatch, configured_media, inputs
):
  block = seed_block(BlockForm(resolver="core.video.v1", content="video"))
  parent = seed_block(BlockForm(resolver="core.text.v1", content="Collection"))
  assert block.id and parent.id
  seed_relation(parent.id, block.id, "attachment")
  if inputs == "text":
    use_text_only_model(configured_media)
  channels = ()
  if inputs != "frames":
    transcript = seed_block(BlockForm(resolver="core.text.v1", content="Transcript"))
    assert transcript.id
    channels = (
      VideoTextChannel(
        role="transcript",
        block_id=transcript.id,
        total_chars=10,
        source="asr",
        complete=False,
        coverage=VideoChannelCoverage(completed_units=1, failed_units=1, total_units=2),
      ),
    )

  async def prepare(self, *, refresh, include_keyframes):
    pool = ASYNC_DB_ENGINE.pool
    assert isinstance(pool, AsyncAdaptedQueuePool) and not pool.checkedout()
    assert not refresh and include_keyframes == (inputs != "text")
    return PreparedVideo(
      VideoFaithfulText(transcript="Transcript" if channels else None),
      channels,
      None,
      "Clip",
      (VideoKeyframe(1000, b"frame", "image/jpeg"),) if include_keyframes else (),
      sampled_keyframe_count=8,
      ocr_status="extracted",
    )

  monkeypatch.setattr(VideoResolver, "prepare_for_interpretation", prepare)
  chat = script_model(
    monkeypatch,
    save_interpretation(block.id, "A clip"),
    AssistantMessage(content="Saved."),
  )
  report = await Media.interpret_missing_media()
  assert report.interpreted == 1
  text, *images = chat.await_args_list[0].args[1][-1].content
  expected = [ImageContentPart(data=b"frame", mime_type="image/jpeg")]
  assert images == ([] if inputs == "text" else expected)
  context = json.loads(text.text)
  assert context["direct_relations"][0]["other_block"]["label"] == "text <Collection>"
  facts = context["focal_block"]["facts"]
  assert facts["sampled_keyframe_count"] == 8 and facts["ocr_status"] == "extracted"
  if channels:
    (channel,) = context["faithful_text_channels"]
    assert not channel["complete"] and channel["coverage"]["failed_units"] == 1
    assert channel["block_id"] == channels[0].block_id
    guidance = " ".join(context["guidance"])
    assert "get_text" in guidance and "read_tool_output" in guidance
  else:
    assert not context["faithful_text_channels"]


@pytest.mark.parametrize(
  ("replies", "reason"),
  [
    pytest.param(("Here is a grounded summary.", None), None, id="forgot-to-save"),
    pytest.param(
      ("  no_interpretation:  Illegible.  ",), "insufficient_evidence", id="abstains"
    ),
    pytest.param(
      ("It might be unreadable.", "NO_INTERPRETATION: No reliable details."),
      "insufficient_evidence",
      id="abstains-after-follow-up",
    ),
    pytest.param(
      ("A summary.", "A revised summary."),
      "missing_interpretation_relation",
      id="never-saves",
    ),
  ],
)
async def test_automatic_interpretation_follows_up_once_and_only_defers_abstention(
  monkeypatch, semantic_content_assets, replies, reason
):
  block = await store_media(
    "core.image.v1", (semantic_content_assets / "image.png").read_bytes()
  )
  assert block.id
  chat = script_model(
    monkeypatch,
    *(AssistantMessage(content=text) for text in replies if text is not None),
    save_interpretation(block.id, "Saved"),
    AssistantMessage(content="Done."),
  )
  report = await Media.interpret_missing_media()
  assert report.selected == 1 and report.failed == report.unavailable == 0
  prompts = [
    message
    for message in chat.await_args_list[-1].args[1]
    if isinstance(message, UserMessage)
  ]
  assert len(prompts) == len(replies)
  if len(prompts) == 2:
    (follow_up,) = prompts[1].content
    assert isinstance(follow_up, TextContentPart)
    assert "submit_graph" in follow_up.text and "NO_INTERPRETATION:" in follow_up.text
  assert (
    report.interpreted
    == len(read_relations(block.id, content="interpretation"))
    == int(reason is None)
  )
  assert report.no_output == int(reason is not None)
  assert [d.reason for d in report.diagnostics] == ([] if reason is None else [reason])
  deferred = [
    edge
    for edge in read_relations(block.id)
    if edge.content.startswith(media_interpretation.DEFERRED_RELATION_PREFIX)
  ]
  if reason == "insufficient_evidence":
    (record,) = deferred
    assert json.loads(
      record.content.removeprefix(media_interpretation.DEFERRED_RELATION_PREFIX)
    ) == {"outcome": "no_output", "reason": reason}
  else:
    assert not deferred


@pytest.mark.parametrize("change", ["delete", "edit"])
async def test_stale_attempt_cannot_defer_changed_media(
  monkeypatch, change, semantic_content_assets
):
  source = await store_media(
    "core.image.v1", (semantic_content_assets / "image.png").read_bytes()
  )
  assert source.id

  async def edit_during_attempt(*args, **kwargs):
    async with graph_uow() as uow:
      if change == "delete":
        await uow.blocks.delete(source.id)
      else:
        await uow.blocks.edit_block(source.id, "new", source.resolver, None)
    return AssistantMessage(content="NO_INTERPRETATION: Blurred.")

  monkeypatch.setattr(AIManager, "chat", edit_during_attempt)
  assert (await Media.interpret_missing_media()).no_output == 1
  assert not read_relations(source.id)
