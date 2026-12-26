import base64
import binascii
from datetime import UTC, datetime
from functools import partial
import io
import json
import re
import secrets
import sys

import anyio
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import ValidationError
from radicale.app import Application
from radicale import httputils, item as dav_item
from radicale.app.base import Access
from radicale.config import load

from app.business.extension import EXTENSION_HOST
from inkcre_core.libs.obsrv.runtime import current_observability
from .codec import complete_task
from .config import CalDAVConfig
from .sync_observation import observe_exchange
from .storage import (
  DAVPreconditionError,
  PutState,
  SyncState,
  put_state,
  sync_state,
  attachment_storage_id,
  move_etag,
  writeback_collections,
)

MAX_BODY = 16 * 1024 * 1024
METHODS = [
  "OPTIONS",
  "PROPFIND",
  "REPORT",
  "GET",
  "HEAD",
  "PUT",
  "DELETE",
  "MKCOL",
  "MKCALENDAR",
  "PROPPATCH",
  "MOVE",
]


async def authenticate(request: Request) -> CalDAVConfig:
  authorization = request.headers.get("authorization", "")
  try:
    scheme, encoded = authorization.split(" ", 1)
    if scheme.lower() != "basic":
      raise ValueError("Invalid scheme")
    username, password = (
      base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
    )
  except (ValueError, UnicodeError, binascii.Error):
    raise unauthorized() from None
  installed = await EXTENSION_HOST.get("inkcre/caldav")
  try:
    config = CalDAVConfig.model_validate(installed.config)
  except ValidationError:
    raise unauthorized() from None
  if (
    username != "inkcre"
    or config.password is None
    or not secrets.compare_digest(password.encode(), config.password.encode())
  ):
    raise unauthorized()
  return config


def unauthorized() -> HTTPException:
  return HTTPException(
    401,
    "Invalid DAV credentials",
    headers={"WWW-Authenticate": 'Basic realm="InKCre", charset="UTF-8"'},
  )


def parse_completion(request: Request, body: bytearray) -> datetime:
  versions = request.headers.getlist("if-match")
  if not versions:
    raise HTTPException(428, "Send If-Match with the current task ETag")
  if len(versions) != 1 or not re.fullmatch(r'"[0-9a-f]{64}"', versions[0]):
    raise HTTPException(400, "A single strong task ETag is required")
  if (
    request.headers.get("content-type", "").partition(";")[0].strip().lower()
    != "application/json"
  ):
    raise HTTPException(415, "Expected application/json")
  try:
    data = json.loads(body)
    if not isinstance(data, dict) or data.keys() != {"completed_at"}:
      raise ValueError
    stamp = data["completed_at"]
    if not isinstance(stamp, str) or not re.fullmatch(
      r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", stamp
    ):
      raise ValueError
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").astimezone(UTC)
  except (OverflowError, ValueError):
    raise HTTPException(
      422, "Expected only completed_at with whole seconds and a time zone"
    ) from None


class DAVApplication(Application):
  def do_PATCH(self, environ, base_prefix, path, user, request_info):
    access = Access(self._rights, user, path)
    if "w" not in access.parent_permissions:
      return httputils.NOT_ALLOWED
    # Use the same single-resource transaction and writeback as PUT. Check the
    # version before patching the stored task, never the rejected client body.
    with self._storage.acquire_lock("w", user, path=path, request="PUT"):
      current = next(iter(self._storage.discover(path)), None)
      if current is None:
        return httputils.NOT_FOUND
      if (
        not isinstance(current, dav_item.Item)
        or current.collection is None
        or not current.href
      ):
        return httputils.CONFLICT
      if current.etag != environ["HTTP_IF_MATCH"]:
        return httputils.PRECONDITION_FAILED
      document = current.vobject_item
      if not complete_task(document, environ["inkcre.completed_at"]):
        return httputils.CONFLICT
      collection = current.collection
      updated, _ = collection.upload(
        current.href, dav_item.Item(collection=collection, vobject_item=document)
      )
      return 204, {"ETag": updated.etag}, None, None

  def do_PROPFIND(self, environ, base_prefix, path, user, request_info):
    with self._storage.acquire_lock("r", user):
      return super().do_PROPFIND(environ, base_prefix, path, user, request_info)

  def do_MOVE(self, environ, base_prefix, path, user, request_info):
    token = move_etag.set(environ.get("HTTP_IF_MATCH"))
    try:
      return super().do_MOVE(environ, base_prefix, path, user, request_info)
    except DAVPreconditionError:
      return httputils.PRECONDITION_FAILED
    finally:
      move_etag.reset(token)


def create_application() -> Application:
  configuration = load([])
  configuration.update(
    {
      "auth": {"type": "remote_user"},
      "rights": {"type": "owner_only", "permit_overwrite_collection": "False"},
      "storage": {
        "type": "extensions.caldav.storage",
        "strict_preconditions": "True",
        "predefined_collections": json.dumps(
          {
            "calendar": {
              "tag": "VCALENDAR",
              "D:displayname": "InKCre 日历",
              "C:supported-calendar-component-set": "VEVENT",
            },
            "tasks": {
              "tag": "VCALENDAR",
              "D:displayname": "InKCre 任务",
              "C:supported-calendar-component-set": "VTODO",
            },
            "contacts": {"tag": "VADDRESSBOOK", "D:displayname": "InKCre 联系人"},
          }
        ),
      },
      "web": {"type": "none"},
      "server": {
        "max_content_length": str(MAX_BODY),
        "max_resource_size": str(MAX_BODY // 2),
      },
      "logging": {
        "bad_put_request_content": "False",
        "request_header_on_debug": "False",
        "request_content_on_debug": "False",
        "response_header_on_debug": "False",
        "response_content_on_debug": "False",
      },
    },
    "InKCre CalDAV extension",
  )
  return DAVApplication(configuration)


def invoke(application: Application, environ: dict) -> Response:
  status_code = 500
  response_headers = []

  def start_response(status, headers, exc_info=None):
    nonlocal status_code, response_headers
    if exc_info:
      raise exc_info[1].with_traceback(exc_info[2])
    status_code = int(status.split(" ", 1)[0])
    response_headers = headers

  result = application(environ, start_response)
  try:
    body = b"".join(result)
  finally:
    close = getattr(result, "close", None)
    if close is not None:
      close()
  response = Response(body, status_code=status_code)
  response.raw_headers = [
    (name.lower().encode("latin-1"), value.encode("latin-1"))
    for name, value in response_headers
  ]
  return response


def register_protocol(router: APIRouter) -> None:
  application = create_application()

  async def dispatch(request: Request, dav_path: str = "") -> Response:
    config = await authenticate(request)
    body = bytearray()
    async for chunk in request.stream():
      if len(body) + len(chunk) > MAX_BODY:
        raise HTTPException(413, "DAV request exceeds 16 MiB")
      body.extend(chunk)
    script = request.scope.get("root_path", "").rstrip("/") + "/caldav"
    environ = {
      "REQUEST_METHOD": request.method,
      "SCRIPT_NAME": script.encode().decode("latin-1"),
      "PATH_INFO": ("/" + dav_path).encode().decode("latin-1"),
      "QUERY_STRING": request.url.query,
      "SERVER_NAME": request.url.hostname or "localhost",
      "SERVER_PORT": str(
        request.url.port or (443 if request.url.scheme == "https" else 80)
      ),
      "SERVER_PROTOCOL": "HTTP/" + request.scope.get("http_version", "1.1"),
      "REMOTE_USER": "inkcre",
      "CONTENT_TYPE": request.headers.get("content-type", ""),
      "CONTENT_LENGTH": str(len(body)),
      "wsgi.version": (1, 0),
      "wsgi.url_scheme": request.url.scheme,
      "wsgi.input": io.BytesIO(body),
      "wsgi.errors": sys.stderr,
      "wsgi.multithread": True,
      "wsgi.multiprocess": True,
      "wsgi.run_once": False,
    }
    for name in (
      "depth",
      "if-match",
      "if-none-match",
      "destination",
      "overwrite",
      "host",
      "user-agent",
      "accept",
      "accept-encoding",
    ):
      if name in request.headers:
        environ["HTTP_" + name.upper().replace("-", "_")] = request.headers[name]
    if request.method == "PATCH":
      environ["inkcre.completed_at"] = parse_completion(request, body)
    token = writeback_collections.set(
      config.nextcloud_writeback.collections
      if request.method in {"PUT", "PATCH"} and config.nextcloud_writeback is not None
      else {}
    )
    storage_token = attachment_storage_id.set(config.attachment_storage_id)
    state = (
      PutState(body, conflict_public_key=config.conflict_public_key)
      if request.method == "PUT"
      else None
    )
    put_token = put_state.set(state)
    sync_token = sync_state.set(
      SyncState()
      if request.method in {"REPORT", "PROPFIND"} and current_observability() is not None
      else None
    )
    try:
      response = await anyio.to_thread.run_sync(partial(invoke, application, environ))
      # Radicale's strict mode also reports 412 for an unconditional overwrite.
      # Only distinguish that case for a resource found in this write transaction.
      if (
        response.status_code == 412
        and state is not None
        and state.previous is not None
        and "HTTP_IF_MATCH" not in environ
        and "HTTP_IF_NONE_MATCH" not in environ
      ):
        response = Response(
          "Send If-Match with the current resource ETag",
          status_code=428,
          media_type="text/plain",
          headers={"Cache-Control": "no-store"},
        )
      if (
        state is not None
        and state.stored is not None
        and response.status_code in (201, 204)
        and not state.matches_submission(state.stored)
      ):
        # A PUT validator can identify the submitted bytes only if stored unchanged.
        del response.headers["etag"]
        del response.headers["last-modified"]
      observe_exchange(
        request,
        dav_path,
        script,
        body,
        response,
      )
      return response
    finally:
      sync_state.reset(sync_token)
      put_state.reset(put_token)
      attachment_storage_id.reset(storage_token)
      writeback_collections.reset(token)

  router.add_api_route("", dispatch, methods=METHODS, include_in_schema=False)
  router.add_api_route(
    "/{dav_path:path}", dispatch, methods=[*METHODS, "PATCH"], include_in_schema=False
  )
