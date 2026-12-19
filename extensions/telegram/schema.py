from __future__ import annotations

import datetime
import typing

import pydantic
from app.schemas.info_base.block import BlockModel


class TelegramPendingFile(pydantic.BaseModel):
  """Telegram's file description until the original content is saved."""

  filename: str | None = None
  mime_type: str | None = None
  size: int | None = pydantic.Field(default=None, ge=0)


class TelegramMessage(pydantic.BaseModel):
  """Telegram message data, including the published 0.1.0 shape."""

  # Imported attachment-only records have no original message identity.
  # Require explicit nulls so new producers cannot silently omit these fields.
  message_id: int | None
  date: datetime.datetime | None
  text: str | None = None
  caption: str | None = None
  reply_to_message_id: int | None = None
  has_media: bool = False
  media_type: str | None = None
  chat_id: int | None = None
  file_id: str | None = pydantic.Field(default=None, min_length=1)
  file_unique_id: str | None = pydantic.Field(default=None, min_length=1)
  pending_file: TelegramPendingFile | None = None
  declared_width: int | None = pydantic.Field(default=None, ge=0)
  declared_height: int | None = pydantic.Field(default=None, ge=0)
  declared_duration: int | None = pydantic.Field(default=None, ge=0)
  audio_title: str | None = None
  audio_performer: str | None = None
  sticker_emoji: str | None = None

  __resolver__: typing.ClassVar[typing.Any] = None


class TelegramSourceConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  bot_token: str = pydantic.Field(
    min_length=1, title="Bot token", json_schema_extra={"format": "password"}
  )
  bound_user_id: int = pydantic.Field(gt=0)
  download_attachments: bool = False
  mode: typing.Literal["polling", "webhook"] = "polling"
  webhook_secret: str | None = pydantic.Field(
    default=None,
    min_length=1,
    max_length=256,
    pattern=r"^[A-Za-z0-9_-]+$",
    repr=False,
    json_schema_extra={"format": "password"},
  )

  @pydantic.model_validator(mode="after")
  def require_webhook_secret(self) -> TelegramSourceConfig:
    if self.mode == "webhook" and self.webhook_secret is None:
      raise ValueError("webhook mode requires webhook_secret")
    return self


class TelegramSourceState(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="allow")

  bot_id: int | None = pydantic.Field(default=None, gt=0)
  last_update_id: int | None = pydantic.Field(default=None, ge=0)
  polling_updated_at: int | None = None
  recent_updates: dict[int, int] = pydantic.Field(default_factory=dict)

  @pydantic.model_validator(mode="after")
  def require_bot_scoped_cursor(self) -> TelegramSourceState:
    if self.last_update_id is not None and self.bot_id is None:
      raise ValueError("last_update_id has no pinned bot_id; create a new Source")
    return self


AttachmentKind = typing.Literal[
  "photo",
  "animation",
  "audio",
  "document",
  "sticker",
  "video",
  "video_note",
  "voice",
]


class TelegramAttachment(pydantic.BaseModel):
  """Retrieval and later-materialization facts for one Telegram file."""

  model_config = pydantic.ConfigDict(extra="forbid")

  kind: AttachmentKind
  file_id: str = pydantic.Field(min_length=1)
  file_unique_id: str = pydantic.Field(min_length=1)
  filename: str | None = None
  mime_type: str | None = None
  file_size: int | None = pydantic.Field(default=None, ge=0)
  width: int | None = pydantic.Field(default=None, ge=0)
  height: int | None = pydantic.Field(default=None, ge=0)
  duration: int | None = pydantic.Field(default=None, ge=0)
  title: str | None = None
  performer: str | None = None
  emoji: str | None = None


class SolvedTelegramAttachment(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)

  root: TelegramAttachment
  content: BlockModel | None = None


class TelegramAttachmentMaterializeRequest(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  block: int
