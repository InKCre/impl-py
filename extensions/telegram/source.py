from __future__ import annotations

from dataclasses import dataclass
import datetime
import time
import typing

import pydantic
import telegram

from app.business.info_base.services import BlockService
from app.business.source import SourceBase, SourceManager
from app.persistence.source.uow import source_uow
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.job import JobModel
from app.schemas.source import SourceModel
from libs.obsrv.main import get_logger

from .resolver import SOURCE_RELATION, TelegramMessageResolver
from .schema import (
  AttachmentKind,
  TelegramMessage,
  TelegramPendingFile,
  TelegramSourceConfig,
  TelegramSourceState,
)


LOGGER = get_logger().getChild(__name__)
MAX_DIAGNOSTICS = 50
UPDATE_RECEIPT_LIFETIME = 48 * 60 * 60


@dataclass(frozen=True)
class PersistedUpdate:
  status: typing.Literal["saved", "unsupported", "duplicate"]
  media_message_id: int | None = None


@dataclass(frozen=True)
class UpdateContent:
  text: BlockForm | None = None
  media_message: TelegramMessage | None = None
  caption: BlockForm | None = None


def _source_state(
  source: SourceModel | None, setup: TelegramSourceConfig, bot_id: int
) -> TelegramSourceState:
  if source is None:
    raise ValueError("Telegram Source no longer exists")
  if TelegramSourceConfig.model_validate(source.config) != setup:
    raise ValueError("Telegram Source configuration changed during collection")
  state = TelegramSourceState.model_validate(source.state or {})
  if state.bot_id is not None and state.bot_id != bot_id:
    raise ValueError("Telegram Source token resolves to a different bot")
  return state


def _polling_cursor(state: TelegramSourceState, cutoff: int) -> int | None:
  if state.polling_updated_at is not None and state.polling_updated_at < cutoff:
    return None
  return state.last_update_id


def _block_id(block: BlockModel) -> int:
  if block.id is None:
    raise RuntimeError("persisted Block has no ID")
  return block.id


def _duration(value: typing.Any) -> int | None:
  if isinstance(value, datetime.timedelta):
    return int(value.total_seconds())
  return value if isinstance(value, int) else None


def _media_message(message: telegram.Message) -> TelegramMessage | None:
  kind: AttachmentKind
  value: typing.Any
  if message.photo:
    kind, value = "photo", max(message.photo, key=lambda photo: photo.width * photo.height)
  elif message.animation is not None:
    kind, value = "animation", message.animation
  else:
    candidates: tuple[tuple[AttachmentKind, typing.Any], ...] = (
      ("audio", message.audio),
      ("document", message.document),
      ("sticker", message.sticker),
      ("video", message.video),
      ("video_note", message.video_note),
      ("voice", message.voice),
    )
    selected = next(((name, item) for name, item in candidates if item is not None), None)
    if selected is None:
      return None
    kind, value = selected
  return TelegramMessage(
    message_id=message.message_id,
    date=message.date,
    chat_id=message.chat_id,
    reply_to_message_id=(
      message.reply_to_message.message_id if message.reply_to_message else None
    ),
    has_media=True,
    media_type=kind,
    file_id=value.file_id,
    file_unique_id=value.file_unique_id,
    pending_file=TelegramPendingFile(
      filename=getattr(value, "file_name", None),
      mime_type=getattr(value, "mime_type", None),
      size=getattr(value, "file_size", None),
    ),
    declared_width=getattr(value, "width", None),
    declared_height=getattr(value, "height", None),
    declared_duration=_duration(getattr(value, "duration", None)),
    audio_title=getattr(value, "title", None),
    audio_performer=getattr(value, "performer", None),
    sticker_emoji=getattr(value, "emoji", None),
  )


def _semantic_text(message: telegram.Message, *, caption: bool = False) -> BlockForm | None:
  value = message.caption if caption else message.text
  if value is None:
    return None
  entities = message.caption_entities if caption else message.entities
  if entities:
    html = message.caption_html if caption else message.text_html
    return BlockForm(resolver="core.html.v1", content=html)
  return BlockForm(resolver="core.text.v1", content=value)


class Source(SourceBase[TelegramSourceConfig], config_cls=TelegramSourceConfig):
  """Collect useful content sent privately by one configured Telegram identity."""

  async def _pin_bot(self, setup: TelegramSourceConfig, bot_id: int) -> TelegramSourceState:
    async with source_uow() as uow:
      source = await uow.sources.get(self._id, lock=True)
      if source is None:
        raise ValueError("Telegram Source no longer exists")
      state = _source_state(source, setup, bot_id)
      if state.bot_id is None:
        state = state.model_copy(update={"bot_id": bot_id})
        source.state = state.model_dump(mode="json", exclude_defaults=True)
        await uow.sources.save(source)
      return state

  async def _persist_update(
    self,
    update_id: int,
    setup: TelegramSourceConfig,
    bot_id: int,
    content: UpdateContent = UpdateContent(),
  ) -> PersistedUpdate:
    async with source_uow() as uow:
      source = await uow.sources.get(self._id, lock=True)
      if source is None:
        raise ValueError("Telegram Source no longer exists")
      state = _source_state(source, setup, bot_id)
      now = int(time.time())
      cutoff = now - UPDATE_RECEIPT_LIFETIME
      polling = setup.mode == "polling"
      last_update_id = _polling_cursor(state, cutoff) if polling else None
      if last_update_id is not None and last_update_id >= update_id:
        return PersistedUpdate("duplicate")
      recent = {key: seen for key, seen in state.recent_updates.items() if seen >= cutoff}
      duplicate = update_id in recent
      if duplicate and not polling:
        return PersistedUpdate("duplicate")

      if not duplicate and content.text is not None:
        await uow.graph.blocks.create(content.text)
      media_message_id = None
      if not duplicate and content.media_message is not None:
        source_anchor = await SourceManager.ensure_block_async(source, uow)
        message_block = await uow.graph.blocks.create(
          TelegramMessageResolver.create_block(content.media_message)
        )
        media_message_id = _block_id(message_block)
        await uow.graph.relations.create(
          _block_id(source_anchor), media_message_id, SOURCE_RELATION
        )
        if content.caption is not None:
          caption_block = await uow.graph.blocks.create(content.caption)
          await uow.graph.relations.create(
            media_message_id, _block_id(caption_block), "caption"
          )

      recent[update_id] = now
      state.bot_id = bot_id
      state.last_update_id = update_id if polling else None
      state.polling_updated_at = now if polling else None
      state.recent_updates = recent
      source.state = state.model_dump(mode="json", exclude_defaults=True)
      await uow.sources.save(source)
      if duplicate:
        return PersistedUpdate("duplicate")
      status = (
        "saved"
        if content.text is not None or content.media_message is not None
        else "unsupported"
      )
      return PersistedUpdate(status, media_message_id)

  @staticmethod
  def _diagnostic(
    diagnostics: list[dict[str, typing.Any]], update_id: int, scope: str, message: str
  ) -> None:
    if len(diagnostics) < MAX_DIAGNOSTICS:
      diagnostics.append({"update_id": update_id, "scope": scope, "message": message})

  async def _notify(
    self,
    bot: telegram.Bot,
    message: telegram.Message,
    outcome: str,
    diagnostics: list[dict[str, typing.Any]],
    update_id: int,
  ) -> None:
    try:
      if outcome in {"saved", "partial"}:
        await bot.set_message_reaction(
          message.chat_id,
          message.message_id,
          telegram.ReactionTypeEmoji("👍"),
        )
      if outcome == "start":
        await bot.send_message(
          message.chat_id,
          "Send or forward useful text and files here. Saved messages receive 👍.",
          reply_to_message_id=message.message_id,
        )
      elif outcome == "unsupported":
        await bot.send_message(
          message.chat_id,
          "This message has no supported content to save.",
          reply_to_message_id=message.message_id,
        )
      elif outcome == "partial":
        await bot.send_message(
          message.chat_id,
          "Attachment metadata was saved, but its bytes were not downloaded; "
          "retry materialization later.",
          reply_to_message_id=message.message_id,
        )
    except telegram.error.TelegramError as error:
      LOGGER.warning("Telegram completion notification failed", exc_info=True)
      self._diagnostic(diagnostics, update_id, "acknowledgement", str(error))

  async def _ingest_update(
    self,
    setup: TelegramSourceConfig,
    bot: telegram.Bot,
    update: telegram.Update,
    diagnostics: list[dict[str, typing.Any]],
  ) -> str:
    update_id, message = update.update_id, update.message
    if message is None or (
      message.chat.type != telegram.constants.ChatType.PRIVATE
      or message.from_user is None
      or message.from_user.id != setup.bound_user_id
    ):
      result = await self._persist_update(update_id, setup, bot.id)
      if result.status == "duplicate":
        return "duplicates"
      return "unauthorized" if message is not None else "unsupported"

    is_start = message.text == "/start"
    try:
      media_message = _media_message(message) if not is_start else None
      text = _semantic_text(message) if not is_start and media_message is None else None
      caption = _semantic_text(message, caption=True) if media_message is not None else None
      result = await self._persist_update(
        update_id,
        setup,
        bot.id,
        UpdateContent(text=text, media_message=media_message, caption=caption),
      )
    except Exception as error:
      self._diagnostic(diagnostics, update_id, "primary", str(error))
      try:
        await bot.send_message(
          message.chat_id,
          "This message was not saved yet and will be retried.",
          reply_to_message_id=message.message_id,
        )
      except telegram.error.TelegramError as notification_error:
        self._diagnostic(
          diagnostics, update_id, "failure_notification", str(notification_error)
        )
      raise

    if result.status == "duplicate":
      return "duplicates"
    if is_start:
      await self._notify(bot, message, "start", diagnostics, update_id)
      return "start"
    outcome = result.status
    if setup.download_attachments and result.media_message_id is not None:
      try:
        block = await BlockService.get(result.media_message_id)
        if block is None:
          raise RuntimeError("persisted Telegram media message disappeared")
        await TelegramMessageResolver(block).materialize_content()
      except Exception as error:
        LOGGER.warning("Telegram attachment enrichment failed", exc_info=True)
        self._diagnostic(diagnostics, update_id, "materialization", str(error))
        await self._notify(bot, message, "partial", diagnostics, update_id)
        return "partial"
    await self._notify(bot, message, outcome, diagnostics, update_id)
    return outcome

  async def receive(self, update: telegram.Update, setup: TelegramSourceConfig) -> None:
    async with telegram.Bot(setup.bot_token) as bot:
      await self._ingest_update(setup, bot, update, [])

  async def collect(self, job: JobModel, config: pydantic.BaseModel) -> None:
    del config
    setup = await self.get_config()
    counts = {
      "saved": 0,
      "partial": 0,
      "unsupported": 0,
      "unauthorized": 0,
      "duplicates": 0,
      "failed": 0,
    }
    diagnostics: list[dict[str, typing.Any]] = []
    job.state = {"counts": counts, "diagnostics": diagnostics}
    if setup.mode == "webhook":
      job.state["skipped"] = "Source receives Telegram updates via webhook"
      return

    async with telegram.Bot(setup.bot_token) as bot:
      state = await self._pin_bot(setup, bot.id)
      cursor = _polling_cursor(state, int(time.time()) - UPDATE_RECEIPT_LIFETIME)
      while True:
        updates = await bot.get_updates(
          offset=None if cursor is None else cursor + 1,
          limit=100,
          timeout=0,
          allowed_updates=["message"],
        )
        if not updates:
          break
        for update in sorted(updates, key=lambda item: item.update_id):
          try:
            outcome = await self._ingest_update(setup, bot, update, diagnostics)
          except Exception:
            counts["failed"] += 1
            raise
          if outcome in counts:
            counts[outcome] += 1
          cursor = update.update_id if cursor is None else max(cursor, update.update_id)
