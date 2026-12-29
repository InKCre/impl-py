import base64
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated

import fastapi
import pydantic

from inkcre_core.libs.obsrv.telemetry import emit_event

from extensions.memos.auth import require_memos_pat
from extensions.memos.config import MemosConfig
from extensions.memos.family import (
  AttachmentApplicationService,
  AttachmentNotFoundError,
  AttachmentOwnershipError,
  AttachmentStorageUnavailableError,
  CanonicalMemo,
  MemoApplicationService,
  MemoNotFoundError,
)
from .adapter import (
  attachment_from_solved,
  attachment_ids,
  canonical_from_create,
  memo_from_solved,
  update_plan,
)
from .pagination import (
  CREATOR_FILTER,
  CommentPageToken,
  PageToken,
  parse_comment_list_query,
  parse_list_query,
)
from .wire import (
  CreateMemoRequest,
  CreateAttachmentRequest,
  GetCurrentUserResponse,
  InstanceProfile,
  ListMemosResponse,
  ListMemoCommentsResponse,
  ListAttachmentsResponse,
  Attachment,
  Memo,
  UpdateMemoRequest,
  UserSetting,
)


MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
MAX_ATTACHMENT_REQUEST_BYTES = 45 * 1024 * 1024


def _bad_request(detail: object) -> fastapi.HTTPException:
  return fastapi.HTTPException(400, detail)


def _invalid_payload(
  model: type[pydantic.BaseModel], error: pydantic.ValidationError
) -> fastapi.HTTPException:
  issues = error.errors(include_context=False, include_input=False, include_url=False)
  first = issues[0]
  # Unknown keys and nested paths can contain arbitrary user data.
  field = next(iter(first["loc"]), None)
  known = set(model.model_fields)
  known.update(info.alias for info in model.model_fields.values() if info.alias)
  known.add("location")  # Moe Memos also sends this currently unsupported field.
  emit_event(
    "memos.validation",
    {
      "inkcre.operation": "memos.validation",
      "outcome": "rejected",
      "error.type": first["type"],
      "reason": str(field) if field in known else "other",
    },
  )
  return _bad_request(issues)


async def _parse_memo[T: pydantic.BaseModel](request: fastapi.Request, model: type[T]) -> T:
  try:
    payload = await request.json()
    if not isinstance(payload, dict):
      raise ValueError("body is not an object")
    return model.model_validate(payload)
  except pydantic.ValidationError as error:
    raise _invalid_payload(model, error) from error
  except ValueError as error:
    raise _bad_request("Request body must be valid JSON") from error


def _memo_id(raw_id: str) -> int:
  try:
    block_id = int(raw_id)
  except ValueError as error:
    raise _bad_request("Memo name must contain an integer block ID") from error
  if block_id <= 0 or str(block_id) != raw_id:
    raise _bad_request("Memo block ID must be positive")
  return block_id


def _validate_attachment_metadata(filename: str, media_type: str) -> None:
  if (
    not filename
    or len(filename) > 1024
    or filename in {".", ".."}
    or any(character in filename for character in ("/", "\\", "\x00"))
  ):
    raise ValueError("filename must be a non-path attachment name")
  if (
    not media_type
    or len(media_type) > 255
    or "/" not in media_type
    or "\r" in media_type
    or "\n" in media_type
  ):
    raise ValueError("type must be a valid media type")


async def _parse_attachment_upload(
  request: fastapi.Request,
) -> tuple[CreateAttachmentRequest, bytes]:
  raw = await request.body()
  if len(raw) > MAX_ATTACHMENT_REQUEST_BYTES:
    raise fastapi.HTTPException(
      413,
      "Attachment request exceeds the 32 MiB decoded limit",
    )
  try:
    body = CreateAttachmentRequest.model_validate_json(raw)
    _validate_attachment_metadata(body.filename, body.type)
    content = base64.b64decode(body.content, validate=True)
  except pydantic.ValidationError as error:
    raise _invalid_payload(CreateAttachmentRequest, error) from error
  except ValueError as error:
    raise _bad_request(str(error)) from error
  if len(content) > MAX_ATTACHMENT_BYTES:
    raise fastapi.HTTPException(
      413,
      "Attachment exceeds the 32 MiB decoded limit",
    )
  return body, content


@contextmanager
def _request_errors(*expected: type[ValueError | LookupError]) -> Generator[None]:
  """Translate only errors the operation attributes to this request."""
  try:
    yield
  except expected as error:
    if isinstance(error, AttachmentStorageUnavailableError):
      raise fastapi.HTTPException(
        409, "The configured Memos attachment storage is unavailable or read-only."
      ) from error
    raise fastapi.HTTPException(
      400 if isinstance(error, ValueError) else 404, str(error)
    ) from error


async def _new_memo(request: fastapi.Request) -> tuple[CanonicalMemo, tuple[int, ...]]:
  body = await _parse_memo(request, CreateMemoRequest)
  with _request_errors(ValueError):
    return canonical_from_create(body), attachment_ids(body.attachments)


def register_backend(root: fastapi.APIRouter) -> None:
  """Attach the public probe and PAT-protected 0.29.1 route groups."""
  public = fastapi.APIRouter(prefix="/api/v1")
  pat = [fastapi.Depends(require_memos_pat)]
  protected = fastapi.APIRouter(prefix="/api/v1", dependencies=pat)
  protected_files = fastapi.APIRouter(prefix="/file", dependencies=pat)

  @public.get("/instance/profile")
  def get_instance_profile() -> InstanceProfile:
    return InstanceProfile()

  @protected.get("/auth/me")
  def get_current_user() -> GetCurrentUserResponse:
    return GetCurrentUserResponse()

  @protected.get("/users/{user_id}/settings/GENERAL")
  def get_general_settings(user_id: str) -> UserSetting:
    if user_id != "inkcre":
      raise fastapi.HTTPException(404, f"User users/{user_id} not found")
    return UserSetting()

  @protected.post("/memos", response_model_exclude_none=True)
  async def create_memo(request: fastapi.Request) -> Memo:
    canonical, attachments = await _new_memo(request)
    with _request_errors(AttachmentNotFoundError, AttachmentOwnershipError):
      saved = await MemoApplicationService.create(canonical, attachment_ids=attachments)
    return memo_from_solved(saved)

  @protected.get("/memos", response_model_exclude_none=True)
  async def list_memos(request: fastapi.Request) -> ListMemosResponse:
    with _request_errors(ValueError):
      page_size, state, cursor = parse_list_query(dict(request.query_params))
    page = await MemoApplicationService.list_top_level(
      archived=state == "ARCHIVED",
      limit=page_size,
      after=cursor,
    )
    return ListMemosResponse(
      memos=[memo_from_solved(memo) for memo in page.memos],
      next_page_token=(
        PageToken(state=state, filter=CREATOR_FILTER, cursor=page.next_cursor).encode()
        if page.next_cursor is not None
        else ""
      ),
    )

  @protected.patch("/memos/{raw_memo_id}", response_model_exclude_none=True)
  async def update_memo(raw_memo_id: str, request: fastapi.Request) -> Memo:
    block_id = _memo_id(raw_memo_id)
    body = await _parse_memo(request, UpdateMemoRequest)
    with _request_errors(ValueError):
      plan = update_plan(body, update_mask=request.query_params.get("updateMask"))
    with _request_errors(
      MemoNotFoundError, AttachmentNotFoundError, AttachmentOwnershipError
    ):
      solved = await MemoApplicationService.update(
        block_id,
        plan.root_patch,
        attachment_ids=plan.attachment_ids,
      )
    return memo_from_solved(solved)

  @protected.post("/memos/{raw_parent_id}/comments", response_model_exclude_none=True)
  async def create_memo_comment(raw_parent_id: str, request: fastapi.Request) -> Memo:
    parent = _memo_id(raw_parent_id)
    canonical, attachments = await _new_memo(request)
    with _request_errors(
      MemoNotFoundError, AttachmentNotFoundError, AttachmentOwnershipError
    ):
      saved = await MemoApplicationService.create_comment(
        parent, canonical, attachment_ids=attachments
      )
    return memo_from_solved(saved)

  @protected.get("/memos/{raw_parent_id}/comments", response_model_exclude_none=True)
  async def list_memo_comments(
    raw_parent_id: str,
    request: fastapi.Request,
  ) -> ListMemoCommentsResponse:
    parent_id = _memo_id(raw_parent_id)
    with _request_errors(ValueError, MemoNotFoundError):
      limit, after_block_id = parse_comment_list_query(
        dict(request.query_params),
        parent_id=parent_id,
      )
      page = await MemoApplicationService.list_comments(
        parent_id,
        limit=limit,
        after_block_id=after_block_id,
      )
    return ListMemoCommentsResponse(
      memos=[memo_from_solved(comment) for comment in page.comments],
      next_page_token=(
        CommentPageToken(parent_id=parent_id, after_block_id=page.next_block_id).encode()
        if page.next_block_id is not None
        else ""
      ),
      total_size=page.total_size,
    )

  @protected.delete("/memos/{raw_memo_id}")
  async def delete_memo(raw_memo_id: str, request: fastapi.Request) -> dict:
    if request.query_params:
      raise _bad_request("Delete memo query parameters are not supported")
    block_id = _memo_id(raw_memo_id)
    with _request_errors(MemoNotFoundError):
      await MemoApplicationService.delete(block_id)
    return {}

  @protected.post("/attachments", response_model_exclude_none=True)
  async def create_attachment(
    request: fastapi.Request,
    config: Annotated[MemosConfig, fastapi.Depends(require_memos_pat)],
  ) -> Attachment:
    body, content = await _parse_attachment_upload(request)
    with _request_errors(
      AttachmentNotFoundError, AttachmentStorageUnavailableError, ValueError
    ):
      memo_id = _memo_id(body.memo.removeprefix("memos/")) if body.memo else None
      if body.memo is not None and body.memo != f"memos/{memo_id}":
        raise ValueError(f"Invalid memo resource name: {body.memo}")
      solved = await AttachmentApplicationService.create(
        filename=body.filename,
        media_type=body.type,
        content=content,
        memo_id=memo_id,
        storage_id=config.attachment_storage_id,
      )
    return attachment_from_solved(solved)

  @protected.get("/attachments", response_model_exclude_none=True)
  async def list_attachments() -> ListAttachmentsResponse:
    attachments = await AttachmentApplicationService.list()
    return ListAttachmentsResponse(
      attachments=[attachment_from_solved(item) for item in attachments]
    )

  @protected.delete("/attachments/{raw_attachment_id}")
  async def delete_attachment(raw_attachment_id: str) -> dict:
    attachment_id_value = _memo_id(raw_attachment_id)
    with _request_errors(AttachmentOwnershipError, AttachmentNotFoundError):
      await AttachmentApplicationService.delete(attachment_id_value)
    return {}

  @protected_files.get("/attachments/{raw_attachment_id}/{filename}")
  async def download_attachment(
    raw_attachment_id: str,
    filename: str,
  ) -> fastapi.Response:
    attachment_id_value = _memo_id(raw_attachment_id)
    with _request_errors(AttachmentNotFoundError):
      media_type, content = await AttachmentApplicationService.download(
        attachment_id_value,
        filename,
      )
    return fastapi.Response(content=content, media_type=media_type)

  root.include_router(public)
  root.include_router(protected)
  root.include_router(protected_files)
