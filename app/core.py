from time import monotonic

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import InvalidatePoolError
from sqlalchemy.pool import ConnectionPoolEntry
from starlette.types import ASGIApp, Receive, Scope, Send

from inkcre_core import Core, CoreOptions
from app.settings import settings
from app.version import APPLICATION_VERSION


IDLE_PING_SECONDS = 30


def _check_idle_connections(engine: Engine) -> None:
  """Probe idle connections before use when the database can suspend."""
  returned_at = "inkcre_returned_at"
  dialect = engine.dialect

  @event.listens_for(engine, "checkin")
  def checkin(connection: DBAPIConnection | None, entry: ConnectionPoolEntry) -> None:
    if connection is not None:
      entry.info[returned_at] = monotonic()

  @event.listens_for(engine, "checkout")
  def checkout(
    connection: DBAPIConnection, entry: ConnectionPoolEntry, _proxy: object
  ) -> None:
    previous_return = entry.info.get(returned_at)
    if previous_return is None or monotonic() - previous_return < IDLE_PING_SECONDS:
      return
    try:
      dialect.do_ping(connection)
    except dialect.loaded_dbapi.Error as error:
      if dialect.is_disconnect(error, connection, None):
        raise InvalidatePoolError("Database disconnected while idle") from error
      raise


def create_core() -> Core:
  """Compose one service-owned SDK instance from application settings."""
  core = Core(
    settings.database_url,
    options=CoreOptions(
      peer_id=settings.peer_id,
      peer_name=settings.peer_name,
      application_version=APPLICATION_VERSION,
      jwt_secret=settings.jwt_secret,
      jwt_default_lifetime_seconds=settings.jwt_default_lifetime_seconds,
      peer_http_timeout_seconds=settings.peer_http_timeout_seconds,
      agent_debug=settings.obsrv.agent_debug,
    ),
  )
  if settings.database_scale_0:
    _check_idle_connections(core.engine.sync_engine)
  return core


CORE = create_core()


class CoreMiddleware:
  """Bind the application's SDK instance for requests, lifespan and child work."""

  def __init__(self, app: ASGIApp, core: Core):
    self.app = app
    self.core = core

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    with self.core.bind():
      await self.app(scope, receive, send)
