"""Exercise Telegram ingress with an isolated PostgreSQL and a Bot API double."""

import asyncio
import uuid

import fastapi
import httpx
import pydantic
import pytest
import sqlmodel
import telegram

from extensions.telegram import Extension
from extensions.telegram.resolver import (
  ATTACHMENT_RESOLVER,
  SOURCE_RELATION,
  TelegramAttachmentResolver,
)
from extensions.telegram.schema import TelegramSourceConfig
from extensions.telegram.source import Source
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.source import SOURCE_COLLECT_JOB_TYPE, SourceManager
from inkcre_core.persistence.source.repository import SourceRepository
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.storage import StorageModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceUpdateForm
from tests.database import TestSession, read_block, read_relations


SOURCE_TYPE = f"{Source.__module__}.{Source.__qualname__}"
SETUP = {"bot_token": "91:bot-token", "bound_user_id": 17}
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
WEBHOOK_SETUP = {
  **SETUP,
  "mode": "webhook",
  "webhook_secret": HEADERS["X-Telegram-Bot-Api-Secret-Token"],
}
PHOTO_BYTES = b"telegram attachment payload"


def test_webhook_config_requires_telegram_secret():
  assert TelegramSourceConfig.model_validate(SETUP).mode == "polling"
  with pytest.raises(pydantic.ValidationError, match="requires webhook_secret"):
    TelegramSourceConfig.model_validate({**SETUP, "mode": "webhook"})
  with pytest.raises(pydantic.ValidationError, match="pattern"):
    TelegramSourceConfig.model_validate(
      {**WEBHOOK_SETUP, "webhook_secret": "invalid token"}
    )


def _update(update_id: int, user_id: int = 17, **content) -> dict:
  return {
    "update_id": update_id,
    "message": {
      "message_id": update_id,
      "date": 1770000000,
      "from": {"id": user_id, "first_name": "Test", "is_bot": False},
      "chat": {"id": user_id, "type": "private"},
      **content,
    },
  }


@pytest.fixture
def bot(monkeypatch):
  class BotDouble:
    id = 91
    reactions: list[int] = []
    replies: list[int] = []
    offsets: list[int | None] = []
    pending: list[telegram.Update] = []

    def __init__(self, token):
      assert token == SETUP["bot_token"]

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      pass

    async def get_updates(self, *, offset, **_):
      self.offsets.append(offset)
      if offset is not None:
        self.pending[:] = [item for item in self.pending if item.update_id >= offset]
      return self.pending.copy()

    async def get_me(self):
      return self

    async def get_file(self, file_id):
      assert file_id == "file"
      return self

    async def download_as_bytearray(self):
      return bytearray(PHOTO_BYTES)

    async def set_message_reaction(self, chat_id, message_id, reaction):
      assert chat_id == 17 and reaction.emoji == "👍"
      self.reactions.append(message_id)

    async def send_message(self, chat_id, text, *, reply_to_message_id):
      assert chat_id == 17 and text
      self.replies.append(reply_to_message_id)

  monkeypatch.setattr(telegram, "Bot", BotDouble)
  return BotDouble


async def _new_source() -> int:
  register_core_resolvers()
  await SourceManager.sync_source_types_async({SOURCE_TYPE: Source})
  source = await SourceManager.create(SOURCE_TYPE, config=WEBHOOK_SETUP)
  assert source.id is not None
  return source.id


def _client() -> httpx.AsyncClient:
  app = fastapi.FastAPI()
  router = fastapi.APIRouter(prefix="/telegram")
  Extension._register_apis(router)
  app.include_router(router)
  return httpx.AsyncClient(
    transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
    base_url="http://test",
  )


def _copies(content: str) -> int:
  with TestSession() as session:
    return len(
      session.exec(
        sqlmodel.select(BlockModel.id).where(BlockModel.content == content)
      ).all()
    )


@pytest.mark.database
def test_webhook_authentication_replay_order_and_attachment(async_runner, bot, sql_reads):
  async def scenario():
    source_id = await _new_source()
    url = f"/telegram/webhook?source_id={source_id}"
    text = f"telegram webhook {uuid.uuid4()}"
    async with _client() as client:
      assert (await client.post(url, json=_update(12, text=text))).status_code == 401
      assert (
        await client.post(
          url,
          json=_update(12, text=text),
          headers={
            "X-Telegram-Bot-Api-Secret-Token": "different",
          },
        )
      ).status_code == 401
      assert (await client.post(url, json={}, headers=HEADERS)).status_code == 400
      assert (
        await client.post("/telegram/attachments/materialize", json={"block": -1})
      ).status_code == 401
      ignored = await client.post(
        url, json=_update(13, user_id=99, text=text), headers=HEADERS
      )
      assert ignored.status_code == 204 and _copies(text) == 0

      responses = await asyncio.gather(
        *[client.post(url, json=_update(12, text=text), headers=HEADERS) for _ in range(4)]
      )
      assert all(response.status_code == 204 for response in responses)
      assert _copies(text) == 1 and bot.reactions == [12]

    caption = f"telegram caption {uuid.uuid4()}"
    photo = _update(
      11,
      caption=caption,
      photo=[{"file_id": "file", "file_unique_id": "unique", "height": 20, "width": 42}],
    )
    async with _client() as client:
      sql_reads.clear()
      assert (await client.post(url, json=photo, headers=HEADERS)).status_code == 204
      assert (
        sum("FROM inkcre.sources " in sql and "FOR UPDATE" in sql for sql in sql_reads) == 1
      )
      assert (await client.post(url, json=photo, headers=HEADERS)).status_code == 204
      assert (
        await client.post(url, json=_update(12, text=text), headers=HEADERS)
      ).status_code == 204
    source = await SourceManager.get(source_id)
    assert source is not None and source.block is not None
    (attachment_link,) = read_relations(source.block, content=SOURCE_RELATION)
    attachment = read_block(attachment_link.to_)
    assert attachment is not None and attachment.resolver == ATTACHMENT_RESOLVER
    (caption_link,) = read_relations(attachment_link.to_, content="caption")
    caption_block = read_block(caption_link.to_)
    assert caption_block is not None and caption_block.content == caption
    assert bot.reactions == [12, 11]
    assert _copies(text) == 1

    with TestSession() as session:
      pool = StorageModel(type="writable_pool", config={"storage_ids": [-4]})
      session.add(pool)
      session.commit()
      pool_id = pool.id
      assert pool_id is not None
    await SourceManager.update(source_id, SourceUpdateForm(storage=pool_id))
    try:
      content = await TelegramAttachmentResolver(attachment).materialize_content()
      assert content.storage == -4
      assert await ResolverManager.get(content).get_raw_content() == PHOTO_BYTES
    finally:
      await SourceManager.update(source_id, SourceUpdateForm(storage=None))
      with TestSession() as session:
        session.delete(session.get_one(StorageModel, pool_id))
        session.commit()

  async_runner.run(scenario())


@pytest.mark.database
def test_webhook_retries_rolled_back_delivery_and_polling_can_resume(
  async_runner, bot, monkeypatch
):
  async def scenario():
    source_id = await _new_source()
    url = f"/telegram/webhook?source_id={source_id}"
    text = f"telegram retry {uuid.uuid4()}"
    payload = _update(53, text=text)
    async with _client() as client:

      async def fail_save(self, source):
        del self, source
        raise RuntimeError("temporary storage failure")

      with monkeypatch.context() as failing_transaction:
        failing_transaction.setattr(SourceRepository, "save", fail_save)
        response = await client.post(url, json=payload, headers=HEADERS)
      assert response.status_code >= 500
      assert _copies(text) == 0 and bot.reactions == []
      assert (await client.post(url, json=payload, headers=HEADERS)).status_code == 204
      assert _copies(text) == 1 and bot.reactions == [53] and bot.replies == [53]

      source = Source(source_id)
      job = JobModel(type=SOURCE_COLLECT_JOB_TYPE, parameters={"source": source_id})
      config = source.validate_collect_config({})
      await source.collect(job, config)
      assert job.state["skipped"] and bot.offsets == []

      await SourceManager.update(source_id, SourceUpdateForm(config=SETUP))
      assert (await client.post(url, json=payload, headers=HEADERS)).status_code == 401
      next_text = f"telegram polling {uuid.uuid4()}"
      next_payload = _update(54, text=next_text)
      for pending_payload in (payload, next_payload):
        update = telegram.Update.de_json(pending_payload, None)
        assert update is not None
        bot.pending.append(update)
      await source.collect(job, config)
      assert bot.offsets == [None, 55] and bot.pending == []
      assert bot.reactions == [53, 54] and _copies(text) == _copies(next_text) == 1
      assert job.state["counts"]["saved"] == job.state["counts"]["duplicates"] == 1

      await SourceManager.update(source_id, SourceUpdateForm(config=WEBHOOK_SETUP))
      assert (await client.post(url, json=next_payload, headers=HEADERS)).status_code == 204
      assert _copies(next_text) == 1 and bot.reactions == [53, 54]

  async_runner.run(scenario())
