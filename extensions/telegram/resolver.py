from __future__ import annotations

import mimetypes
from contextlib import nullcontext
from functools import partial
from pathlib import Path

import telegram

from app.business.info_base.services import BlockService
from app.business.info_base.resolver import Resolver, ResolverManager, TextProjectionContext
from app.business.info_base.resolver.inspection import detect_media_type
from app.business.info_base.resolver.label import format_label
from app.business.source.config import resolve_writable_storage_async
from app.persistence.source.uow import SourceUnitOfWork, source_uow
from app.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from app.schemas.info_base.main import StarsGraphForm
from app.schemas.source import SourceModel

from .schema import (
  SolvedTelegramAttachment,
  TelegramAttachment,
  TelegramMessage,
  TelegramPendingFile,
  TelegramSourceConfig,
  TelegramSourceState,
)


ATTACHMENT_RESOLVER = "extensions.telegram.attachment.v1"
MESSAGE_RESOLVER = "extensions.telegram.message.v1"
CONTENT_RELATION = "content"
SOURCE_RELATION = "collects"


class TelegramMaterializationUnavailable(RuntimeError):
  """The attachment's exact live Telegram access context is unavailable."""


def _id(block: BlockModel) -> int:
  if block.id is None:
    raise RuntimeError("persisted Block has no ID")
  return block.id


class TelegramMessageResolver(
  Resolver[TelegramMessage, str],
  rso_type=MESSAGE_RESOLVER,
):
  """Resolve a Telegram media message or a published 0.1.0 message."""

  def __post_init__(self, raw_content):
    if raw_content is not None:
      self.set_solved_content(TelegramMessage.model_validate_json(raw_content))

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> TelegramMessage:
    del materialize_missing
    return TelegramMessage.model_validate_json(await self.get_raw_content(refresh=refresh))

  @classmethod
  def create_block(cls, content: TelegramMessage, storage: int | None = None) -> BlockForm:
    return BlockForm(
      resolver=cls.__rsotype__,
      content=content.model_dump_json(exclude_defaults=True),
      storage=storage,
    )

  @classmethod
  def create_graph(cls, message: TelegramMessage) -> StarsGraphForm:
    return StarsGraphForm(block=cls.create_block(message))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str | None:
    del context
    message = await self.get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )
    parts = [message.text or message.caption]
    if message.pending_file is not None:
      parts.extend((message.pending_file.filename, message.pending_file.mime_type))
    parts.extend((message.audio_title, message.audio_performer, message.sticker_emoji))
    if message.has_media and message.media_type:
      parts.append(f"[{message.media_type}]")
    return "\n".join(part for part in parts if part) or None

  async def get_label(self, *, refresh: bool = False) -> str:
    message = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_label(
      "telegram message",
      message.text
      or message.caption
      or message.audio_title
      or (
        str(message.message_id) if message.message_id is not None else message.media_type
      ),
      first_line=True,
    )

  async def materialize_content(self) -> BlockModel:
    message = await self.get_solved_content(materialize_missing=False)
    return await _materialize_content(
      self.block_id,
      self.__rsotype__,
      message.file_id,
      message.media_type,
      message.pending_file,
    )


class TelegramAttachmentResolver(
  Resolver[SolvedTelegramAttachment, str],
  rso_type=ATTACHMENT_RESOLVER,
):
  """Read and materialize legacy attachment roots without creating new ones."""

  async def _root(self, refresh: bool = False) -> TelegramAttachment:
    return TelegramAttachment.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> SolvedTelegramAttachment:
    del materialize_missing
    root = await self._root(refresh)
    relations = await self.get_relations(
      include_in=False, include_out=True, refresh=refresh
    )
    content_ids = [
      relation.to_ for relation in relations if relation.content == CONTENT_RELATION
    ]
    if len(content_ids) > 1:
      raise RuntimeError(
        f"Telegram attachment {self.block_id} has multiple content children"
      )
    content = await BlockService.get(content_ids[0]) if content_ids else None
    return SolvedTelegramAttachment(root=root, content=content)

  async def lexical_fields(self, *, materialize_missing: bool) -> tuple[str | None, str]:
    root = await self._root()
    return self._text(root), self._label(root)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str | None:
    del context, materialize_missing
    return self._text(await self._root(refresh))

  @staticmethod
  def _text(root: TelegramAttachment) -> str | None:
    values = [
      root.filename,
      root.title,
      root.performer,
      root.mime_type,
      root.kind,
      root.emoji,
    ]
    return "\n".join(value for value in values if value) or None

  async def get_label(self, *, refresh: bool = False) -> str:
    return self._label(await self._root(refresh))

  @staticmethod
  def _label(root: TelegramAttachment) -> str:
    return format_label(f"telegram {root.kind}", root.filename or root.title or root.emoji)

  async def materialize_content(self) -> BlockModel:
    root = await self._root()
    return await _materialize_content(
      self.block_id,
      self.__rsotype__,
      root.file_id,
      root.kind,
      TelegramPendingFile(
        filename=root.filename, mime_type=root.mime_type, size=root.file_size
      ),
    )


async def _get_owning_source(block_id: int, uow: SourceUnitOfWork) -> SourceModel:
  relations = await uow.graph.relations.get(
    block_id, include_out=False, content=SOURCE_RELATION
  )
  sources = [
    source
    for relation in relations
    if (source := await uow.sources.get_by_block(relation.from_)) is not None
  ]
  if len(sources) != 1:
    raise TelegramMaterializationUnavailable(
      "Telegram media has no unique live owning Source"
    )
  return sources[0]


async def _get_materialized_content(
  block_id: int, uow: SourceUnitOfWork
) -> BlockModel | None:
  relations = await uow.graph.relations.get(
    block_id, include_in=False, content=CONTENT_RELATION
  )
  if len(relations) > 1:
    raise RuntimeError("Telegram media has multiple content children")
  if not relations:
    return None
  content = await uow.graph.blocks.get(relations[0].to_)
  if content is None:
    raise RuntimeError("Telegram media content child is missing")
  return content


async def _materialize_content(
  block_id: int,
  root_resolver: str,
  file_id: str | None,
  kind: str | None,
  pending: TelegramPendingFile | None,
) -> BlockModel:
  async with source_uow() as uow:
    existing = await _get_materialized_content(block_id, uow)
    if existing is not None:
      return existing
    if file_id is None:
      raise TelegramMaterializationUnavailable(
        "Telegram message has no saved file reference"
      )
    source = await _get_owning_source(block_id, uow)

  setup = TelegramSourceConfig.model_validate(source.config)
  state = TelegramSourceState.model_validate(source.state or {})
  if state.bot_id is None:
    raise TelegramMaterializationUnavailable("Telegram Source has no pinned bot identity")
  try:
    async with telegram.Bot(setup.bot_token) as bot:
      identity = await bot.get_me()
      if identity.id != state.bot_id:
        raise TelegramMaterializationUnavailable("Telegram Source bot identity changed")
      remote = await bot.get_file(file_id)
      body = bytes(await remote.download_as_bytearray())
  except telegram.error.BadRequest as error:
    raise TelegramMaterializationUnavailable(str(error)) from error

  filename = pending.filename if pending is not None else None
  declared = pending.mime_type if pending is not None else None
  detected = detect_media_type(body)
  guessed = mimetypes.guess_type(Path(filename).name)[0] if filename else None
  by_kind = {
    "photo": "core.image.v1",
    "sticker": "core.image.v1",
    "animation": "core.video.v1",
    "video": "core.video.v1",
    "video_note": "core.video.v1",
    "audio": "core.audio.v1",
    "voice": "core.audio.v1",
  }
  resolver_id = (
    ResolverManager.match_media_type(detected)
    or ResolverManager.match_media_type(declared)
    or ResolverManager.match_media_type(guessed)
    or by_kind.get(kind or "")
    or "core.file.v1"
  )
  file_metadata = FileMetadata(
    filename=filename,
    media_type=detected or declared or guessed,
    size=len(body),
    origin="inkcre/telegram",
  )

  source_id = source.id
  async with source_uow() as uow:
    existing = await _get_materialized_content(block_id, uow)
    if existing is not None:
      return existing
    if source_id is None:
      raise TelegramMaterializationUnavailable("Telegram Source has no identity")
    live_source = await uow.sources.get(source_id)
    if live_source is None:
      raise TelegramMaterializationUnavailable("Telegram Source no longer exists")
    storage = await resolve_writable_storage_async(live_source, uow)

  write = (
    storage.prepare_write(body)
    if hasattr(storage, "prepare_write")
    else nullcontext(partial(storage.create_content, body))
  )
  async with write as write_pointer, source_uow() as uow:
    root = await uow.graph.blocks.get(block_id, lock=True)
    if root is None or root.resolver != root_resolver:
      raise TelegramMaterializationUnavailable("Telegram media block no longer exists")
    existing = await _get_materialized_content(block_id, uow)
    if existing is not None:
      return existing
    if await uow.sources.get(source_id) is None:
      raise TelegramMaterializationUnavailable("Telegram Source no longer exists")
    if root_resolver == MESSAGE_RESOLVER:
      message = TelegramMessage.model_validate_json(root.content)
      if message.file_id != file_id or message.pending_file != pending:
        raise TelegramMaterializationUnavailable("Telegram message file reference changed")
      if message.pending_file is not None:
        message.pending_file = None
        root.content = message.model_dump_json(exclude_defaults=True)
        await uow.graph.blocks.save(root)
    pointer = await write_pointer(uow.graph.storage)
    child = await uow.graph.blocks.create(
      BlockForm(
        storage=storage.storage_id,
        resolver=resolver_id,
        content=file_metadata.wrap(pointer),
      )
    )
    await uow.graph.relations.create(_id(root), _id(child), CONTENT_RELATION)
    return child
