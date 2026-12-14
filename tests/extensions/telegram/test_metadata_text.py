import pytest

from extensions.telegram.resolver import TelegramAttachmentResolver
from extensions.telegram.schema import TelegramAttachment
from inkcre_core.schemas.info_base.block import BlockModel


def test_text_uses_attachment_metadata_without_reading_the_copy(async_runner, monkeypatch):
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
      async_runner.run(TelegramAttachmentResolver(block).get_text(context=context))
      == "footage.mp4\nvideo"
    )
