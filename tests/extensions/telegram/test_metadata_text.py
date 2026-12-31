import pytest

from extensions.telegram.resolver import TelegramAttachmentResolver, TelegramMessageResolver
from extensions.telegram.schema import TelegramAttachment
from inkcre_core.schemas.info_base.block import BlockModel


async def test_text_uses_attachment_metadata_without_reading_the_copy(monkeypatch):
  attachment = TelegramAttachment(
    kind="video", file_id="example", file_unique_id="example-id", filename="footage.mp4"
  )
  block = BlockModel(
    id=12,
    resolver=TelegramAttachmentResolver.__rsotype__,
    content=attachment.model_dump_json(),
  )

  async def unexpected(*args, **kwargs):
    pytest.fail("Metadata text must not load the saved copy")

  monkeypatch.setattr(TelegramAttachmentResolver, "get_relations", unexpected)
  for context in ("lexical", "default"):
    assert (
      await TelegramAttachmentResolver(block).get_text(context=context)
      == "footage.mp4\nvideo"
    )


@pytest.mark.parametrize(
  "data, expected",
  [
    ('"caption":"Legacy caption"', "Legacy caption\n[video]"),
    (
      '"file_id":"doc","pending_file":{"filename":"footage.mp4","mime_type":"video/mp4"}',
      "footage.mp4\nvideo/mp4\n[video]",
    ),
  ],
)
async def test_message_text_keeps_legacy_caption_and_projects_pending_file(
  monkeypatch, data, expected
):
  block = BlockModel(
    id=12,
    resolver=TelegramMessageResolver.__rsotype__,
    content=(
      '{"message_id":12,"date":"2026-12-01T00:00:00Z",'
      f'"has_media":true,"media_type":"video",{data}}}'
    ),
  )

  async def unexpected(*args, **kwargs):
    pytest.fail("Message text must not inspect related Blocks")

  monkeypatch.setattr(TelegramMessageResolver, "get_relations", unexpected)
  assert await TelegramMessageResolver(block).get_text(context="lexical") == expected
