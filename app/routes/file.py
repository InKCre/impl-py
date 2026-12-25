import mimetypes
import re
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel

from inkcre_core.business.info_base.files import MAX_FILE_BYTES, upload_file
from inkcre_core.business.info_base.resolver.inspection import detect_media_type

ROUTER = APIRouter(prefix="/files", tags=["file"])
# Python 3.12 omits these from its type map, and content detection cannot tell them apart.
OFFICE_TYPES = {
  suffix: f"application/vnd.openxmlformats-officedocument.{kind}"
  for suffix, kind in {
    ".docx": "wordprocessingml.document",
    ".pptx": "presentationml.presentation",
    ".xlsx": "spreadsheetml.sheet",
  }.items()
}
MEDIA_TYPE = re.compile(r"[\w!#$&^_.+*-]+/[\w!#$&^_.+*-]+", re.ASCII)


class UploadedFile(BaseModel):
  id: int
  filename: str
  media_type: str
  size: int
  reused: bool


@ROUTER.post(
  "",
  responses={
    401: {"description": "A valid Peer JWT is required"},
    413: {"description": "The file exceeds 16 MiB"},
  },
  openapi_extra={
    "requestBody": {
      "required": True,
      "content": {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
      },
    },
  },
)
async def file_upload(
  request: Request,
  filename: Annotated[str, Query(min_length=1, max_length=255)],
  content_type: Annotated[str | None, Header()] = None,
  content_length: Annotated[int | None, Header(ge=0)] = None,
) -> UploadedFile:
  """Store the raw request body as a Core file Block."""
  if (
    filename in {".", ".."}
    or "/" in filename
    or "\\" in filename
    or not filename.isprintable()
  ):
    raise HTTPException(422, "filename must be a printable basename")
  media_type = content_type.partition(";")[0].strip().lower() if content_type else None
  if media_type is not None and (
    len(media_type) > 255 or not MEDIA_TYPE.fullmatch(media_type)
  ):
    raise HTTPException(422, "Invalid Content-Type")

  too_large = HTTPException(413, f"File exceeds {MAX_FILE_BYTES} bytes")
  if content_length is not None and content_length > MAX_FILE_BYTES:
    raise too_large
  body = bytearray()
  async for chunk in request.stream():
    if len(body) + len(chunk) > MAX_FILE_BYTES:
      raise too_large
    body.extend(chunk)

  data = bytes(body)
  if media_type is None:
    media_type = (
      OFFICE_TYPES.get(PurePath(filename).suffix.lower())
      or mimetypes.guess_type(filename)[0]
      or detect_media_type(data)
      or "application/octet-stream"
    )
  block, reused = await upload_file(data, filename, media_type)
  assert block.id is not None
  return UploadedFile(
    id=block.id, filename=filename, media_type=media_type, size=len(data), reused=reused
  )
