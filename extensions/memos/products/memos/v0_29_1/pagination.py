import base64
from typing import Final, Literal, Self

import pydantic

from extensions.memos.family import MemoCursor
from .wire import MemosState


CREATOR_FILTER: Final = 'creator == "users/inkcre"'


class _Token(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)
  version: Literal[1] = 1

  def encode(self) -> str:
    return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

  @classmethod
  def decode(cls, value: str, error: str) -> Self:
    try:
      padded = value + "=" * (-len(value) % 4)
      return cls.model_validate_json(
        base64.b64decode(padded, altchars=b"-_", validate=True)
      )
    except ValueError as cause:
      raise ValueError(error) from cause


class PageToken(_Token):
  generation: Literal["memos-0.29.1"] = "memos-0.29.1"
  state: MemosState
  filter: Literal['creator == "users/inkcre"']
  cursor: MemoCursor


class CommentPageToken(_Token):
  generation: Literal["memos-0.29.1-comments"] = "memos-0.29.1-comments"
  parent_id: int = pydantic.Field(gt=0)
  after_block_id: int = pydantic.Field(gt=0)


def parse_list_query(query: dict[str, str]) -> tuple[int, MemosState, MemoCursor | None]:
  unknown = set(query) - {"pageSize", "pageToken", "state", "filter"}
  if unknown:
    raise ValueError(f"Unsupported list query: {min(unknown)}")
  try:
    size = int(query.get("pageSize", "50"))
  except ValueError as error:
    raise ValueError("pageSize must be an integer") from error
  limit = 50 if size <= 0 else min(size, 1000)
  state = query.get("state", "NORMAL")
  if state not in ("NORMAL", "ARCHIVED"):
    raise ValueError("state must be NORMAL or ARCHIVED")
  if query.get("filter") != CREATOR_FILTER:
    raise ValueError("filter must select the deployment creator")
  if not (value := query.get("pageToken")):
    return limit, state, None
  token = PageToken.decode(value, "Invalid page token")
  if token.state != state:
    raise ValueError("Page token does not belong to this memo query")
  return limit, state, token.cursor


def parse_comment_list_query(
  query: dict[str, str], *, parent_id: int
) -> tuple[int, int | None]:
  unknown = set(query) - {"pageSize", "pageToken", "orderBy"}
  if unknown:
    raise ValueError(f"Unsupported comment list query: {min(unknown)}")
  if query.get("orderBy"):
    raise ValueError("Custom comment orderBy is not supported")
  try:
    size = int(query.get("pageSize", "10"))
  except ValueError as error:
    raise ValueError("pageSize must be an integer") from error
  limit = 10 if size <= 0 else min(size, 1000)
  if not (value := query.get("pageToken")):
    return limit, None
  token = CommentPageToken.decode(value, "Invalid comment page token")
  if token.parent_id != parent_id:
    raise ValueError("Comment page token does not belong to this parent memo")
  return limit, token.after_block_id
