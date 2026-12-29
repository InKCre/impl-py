from collections.abc import Sequence
from typing import Annotated
from uuid import UUID
import contextlib

import fastapi
import fastapi.exceptions
import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import psycopg.errors
from sqlalchemy.exc import IntegrityError

from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import AIRateLimited
from inkcre_core.business.retrieval_delegation import RetrievalDelegationError
from inkcre_core.schemas.pagination import InvalidCursor


PageLimit = Annotated[int | None, fastapi.Query(gt=0)]


def page(
  key: str, result: tuple[Sequence[object], int | str | UUID | None]
) -> dict[str, object]:
  rows, cursor = result
  return {key: rows, "next_cursor": cursor}


def deleted(removed: bool, detail: str) -> None:
  if not removed:
    raise fastapi.HTTPException(404, detail)


def found[T](value: T | None, detail: str) -> T:
  if value is None:
    raise fastapi.HTTPException(404, detail)
  return value


@contextlib.contextmanager
def http_error(status: int, *expected: type[Exception], detail: str | None = None):
  """Translate only the named failures of the enclosed operation."""
  try:
    yield
  except expected as error:
    raise fastapi.HTTPException(status, str(error) if detail is None else detail) from error


async def bounded_body(
  request: fastapi.Request,
  limit: int,
  detail: str,
  *,
  content_length: int | None = None,
) -> bytes:
  """Do not buffer a chunk that would exceed the route's limit."""
  if content_length is not None and content_length > limit:
    raise fastapi.HTTPException(413, detail)
  body = bytearray()
  async for chunk in request.stream():
    if len(body) + len(chunk) > limit:
      raise fastapi.HTTPException(413, detail)
    body.extend(chunk)
  return bytes(body)


@contextlib.contextmanager
def database_write():
  """Translate database-owned reference/invariant conflicts for an explicit write.

  Do not pre-read referenced rows or repeat CHECK predicates in the adapter.
  This is not a global database-error handler: connection faults, programming
  errors and generated-key collisions still propagate as server failures.
  """
  try:
    yield
  except IntegrityError as error:
    if not isinstance(
      error.orig, (psycopg.errors.ForeignKeyViolation, psycopg.errors.CheckViolation)
    ):
      raise
    detail = {"message": error.orig.diag.message_primary}
    if error.orig.diag.constraint_name:
      detail["constraint"] = error.orig.diag.constraint_name
    raise fastapi.exceptions.HTTPException(409, detail) from error


@contextlib.contextmanager
def request_input(*path: str | int, strip: tuple[str | int, ...] = ()):
  """Map only the enclosed input operation, never Resolver execution/output."""

  def location(parts):
    parts = tuple(parts)
    if strip and parts[: len(strip)] == strip:
      parts = parts[len(strip) :]
    return ("body", *path, *parts)

  try:
    yield
  except pydantic.ValidationError as error:
    details = [
      {**item, "loc": location(item["loc"])} for item in error.errors(include_url=False)
    ]
    raise fastapi.exceptions.RequestValidationError(details) from error
  except jsonschema.ValidationError as error:
    raise fastapi.exceptions.RequestValidationError(
      [
        {
          "loc": location(error.absolute_path),
          "msg": error.message,
          "type": "json_schema",
          "input": error.instance,
        }
      ]
    ) from error


@contextlib.contextmanager
def ranked_retrieval():
  """Translate errors at the executing Peer, including when routers are mounted alone."""
  try:
    yield
  except AIQuotaExceeded as error:
    raise fastapi.exceptions.HTTPException(429, "AI budget unavailable") from error
  except AIRateLimited as error:
    raise fastapi.exceptions.HTTPException(
      429, str(error), headers={"Retry-After": str(error.retry_after)}
    ) from error
  except InvalidCursor as error:
    raise fastapi.exceptions.RequestValidationError(
      [{"loc": ("body", "cursor"), "msg": str(error), "type": "value_error"}]
    ) from error
  except RetrievalDelegationError as error:
    # Preserve input rejections without forwarding a Peer's private diagnostics.
    raise fastapi.exceptions.HTTPException(
      422 if error.status == 422 else 502, str(error)
    ) from error
