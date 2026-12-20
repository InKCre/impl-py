import typing
from urllib.parse import urlsplit

import pydantic


JSONValue: typing.TypeAlias = pydantic.JsonValue


class FunctionTool(pydantic.BaseModel):
  """One caller-owned function Tool exposed to an AI model."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  id: str = pydantic.Field(min_length=1)
  description: str
  input_schema: dict[str, JSONValue]


class ToolCall(pydantic.BaseModel):
  """One model-authored request to invoke a caller-owned Tool."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  id: str = pydantic.Field(min_length=1)
  tool: str = pydantic.Field(min_length=1)
  arguments: dict[str, JSONValue]


class ToolResult(pydantic.BaseModel):
  """One caller-side result correlated to a ToolCall."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  tool_call_id: str = pydantic.Field(min_length=1)
  content: JSONValue
  is_error: bool = False


class NamedToolChoice(pydantic.BaseModel):
  """Require one exact caller-owned Tool."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["function"] = "function"
  tool: str = pydantic.Field(min_length=1)


ToolChoice: typing.TypeAlias = typing.Literal["none", "auto", "required"] | NamedToolChoice


class SystemMessage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["system"] = "system"
  content: str


class TextContentPart(pydantic.BaseModel):
  """One authored text item in an ordered multimodal User message."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["text"] = "text"
  text: str = pydantic.Field(min_length=1)


class _MediaContentPart(pydantic.BaseModel):
  """AI-owned media transfer value, independent of Block and Storage identity."""

  model_config = pydantic.ConfigDict(
    extra="forbid",
    frozen=True,
    ser_json_bytes="base64",
    val_json_bytes="base64",
  )

  data: bytes = pydantic.Field(min_length=1)
  mime_type: str = pydantic.Field(min_length=1)
  transfer_url: str | None = None

  @pydantic.field_validator("mime_type")
  @classmethod
  def normalized_mime_type(cls, value: str) -> str:
    normalized = value.partition(";")[0].strip().lower()
    if "/" not in normalized or any(character.isspace() for character in normalized):
      raise ValueError("mime_type must be one concrete media type")
    return normalized

  @pydantic.field_validator("transfer_url")
  @classmethod
  def http_transfer_url(cls, value: str | None) -> str | None:
    if value is None:
      return None
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
      raise ValueError("transfer_url must be one absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
      raise ValueError("transfer_url must not contain user-info credentials")
    return value


class ImageContentPart(_MediaContentPart):
  type: typing.Literal["image"] = "image"

  @pydantic.field_validator("mime_type")
  @classmethod
  def image_mime_type(cls, value: str) -> str:
    if not value.startswith("image/"):
      raise ValueError("ImageContentPart requires an image MIME type")
    return value


class AudioContentPart(_MediaContentPart):
  type: typing.Literal["audio"] = "audio"

  @pydantic.field_validator("mime_type")
  @classmethod
  def audio_mime_type(cls, value: str) -> str:
    if not value.startswith("audio/"):
      raise ValueError("AudioContentPart requires an audio MIME type")
    return value


class VideoContentPart(_MediaContentPart):
  type: typing.Literal["video"] = "video"

  @pydantic.field_validator("mime_type")
  @classmethod
  def video_mime_type(cls, value: str) -> str:
    if not value.startswith("video/"):
      raise ValueError("VideoContentPart requires a video MIME type")
    return value


UserContentPart: typing.TypeAlias = typing.Annotated[
  TextContentPart | ImageContentPart | AudioContentPart | VideoContentPart,
  pydantic.Field(discriminator="type"),
]


class UserMessage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(
    extra="forbid",
    frozen=True,
    ser_json_bytes="base64",
    val_json_bytes="base64",
  )

  type: typing.Literal["user"] = "user"
  content: tuple[UserContentPart, ...] = pydantic.Field(min_length=1)


class AssistantContinuation(pydantic.BaseModel):
  """Opaque provider items retained in history for stateless continuation."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  dialect: str
  items: tuple[dict[str, JSONValue], ...] = pydantic.Field(min_length=1, repr=False)


class AssistantMessage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["assistant"] = "assistant"
  content: str | None = None
  tool_calls: tuple[ToolCall, ...] = ()
  continuation: AssistantContinuation | None = pydantic.Field(
    default=None, repr=False, exclude_if=lambda value: value is None
  )

  @pydantic.model_validator(mode="after")
  def unique_tool_call_ids(self) -> "AssistantMessage":
    if len({call.id for call in self.tool_calls}) != len(self.tool_calls):
      raise ValueError("AssistantMessage ToolCall IDs must be unique")
    return self


class ToolResultMessage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["tool_result"] = "tool_result"
  results: tuple[ToolResult, ...] = pydantic.Field(min_length=1)

  @pydantic.model_validator(mode="after")
  def unique_tool_call_ids(self) -> "ToolResultMessage":
    if len({result.tool_call_id for result in self.results}) != len(self.results):
      raise ValueError("ToolResultMessage ToolCall IDs must be unique")
    return self


Message: typing.TypeAlias = typing.Annotated[
  SystemMessage | UserMessage | AssistantMessage | ToolResultMessage,
  pydantic.Field(discriminator="type"),
]

_MESSAGES_ADAPTER = pydantic.TypeAdapter(tuple[Message, ...])


def validate_message_history(value: object) -> tuple[Message, ...]:
  """Validate canonical types and every closed Assistant/ToolResult pair."""
  return validate_tool_pairs(_MESSAGES_ADAPTER.validate_python(value))


def validate_tool_pairs(
  messages: tuple[Message, ...], *, allow_pending: bool = False
) -> tuple[Message, ...]:
  """Check adjacent calls and results in an already parsed message sequence."""
  stream = iter(messages)
  for message in stream:
    if isinstance(message, ToolResultMessage):
      raise ValueError("ToolResultMessage must follow an AssistantMessage with ToolCalls")
    if isinstance(message, AssistantMessage) and message.tool_calls:
      result = next(stream, None)
      if result is None and allow_pending:
        break
      if not isinstance(result, ToolResultMessage):
        raise ValueError("AssistantMessage ToolCalls require an adjacent ToolResultMessage")
      call_ids = {call.id for call in message.tool_calls}
      if {item.tool_call_id for item in result.results} != call_ids:
        raise ValueError("ToolResultMessage must exactly cover preceding ToolCall IDs")
  return messages
