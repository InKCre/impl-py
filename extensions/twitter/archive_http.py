from __future__ import annotations

import fastapi
from fastapi import Request, Response

from .archive_schema import ArchiveBatch, ArchiveQuery, QueryResponse, SubmitResponse
from .archive_session import (
  PROTOCOL_HEADERS,
  session_claims,
  accepts_json,
  archive_source,
  start_session,
  router as session_router,
  renewal_due,
  x_monkey_base_url,
)
from .x_monkey import query_archive, submit_archive

router = fastapi.APIRouter()
router.include_router(session_router)
CLIENT_HEADER = "x-tweet-db-client"
CLIENT_NAME = "x-monkey"


def _protocol_error(status: int) -> fastapi.responses.JSONResponse:
  return fastapi.responses.JSONResponse(
    {"error": "archive session or request headers are invalid"},
    status_code=status,
    headers=PROTOCOL_HEADERS,
  )


async def _authorize_archive_request(
  request: Request, response: Response
) -> fastapi.responses.JSONResponse | None:
  allowed, base_url = await archive_source(request)
  if not allowed:
    return _protocol_error(403)
  if not accepts_json(request):
    return _protocol_error(415)
  if request.headers.get(CLIENT_HEADER) != CLIENT_NAME:
    return _protocol_error(400)
  claims = session_claims(request)
  if claims is None:
    return _protocol_error(401)
  if renewal_due(claims):
    base_url = base_url or await x_monkey_base_url()
    if base_url:
      start_session(response, base_url)
  response.headers.update(PROTOCOL_HEADERS)
  return None


@router.post(
  "/api/v1/archive/query",
  response_model=QueryResponse,
  response_model_exclude_unset=True,
)
async def archive_query(body: ArchiveQuery, request: Request, response: Response):
  failure = await _authorize_archive_request(request, response)
  return failure if failure is not None else await query_archive(body)


@router.post(
  "/api/v1/archive/submit",
  response_model=SubmitResponse,
  response_model_exclude_unset=True,
)
async def archive_submit(body: ArchiveBatch, request: Request, response: Response):
  failure = await _authorize_archive_request(request, response)
  return failure if failure is not None else await submit_archive(body)


__all__ = ["CLIENT_HEADER", "CLIENT_NAME", "router"]
