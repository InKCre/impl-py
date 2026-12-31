from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, AsyncExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import (
  AsyncEngine,
  AsyncSession,
  async_sessionmaker,
  create_async_engine,
)

if TYPE_CHECKING:
  from .libs.obsrv.runtime import ObservationRuntime
  from .libs.obsrv.telemetry import _Runtime
  from .business.agent.debug import DebugWriter
  from .business.job import _Execution
  from .business.peer.contracts import PeerInbound, PeerOutboundFactory
  from .business.peer.main import _ConfirmedPublication


@dataclass(frozen=True)
class CoreOptions:
  """Runtime values supplied by the consumer, independent of dotenv or HTTP servers."""

  peer_id: UUID = field(default_factory=uuid4)
  peer_name: str = "InKCre Python"
  application_version: str = "development"
  jwt_secret: str = ""
  jwt_default_lifetime_seconds: int = 60
  peer_http_timeout_seconds: float = 30
  agent_debug: bool = False


_CURRENT: ContextVar[Core] = ContextVar("inkcre_core")


def current_core() -> Core:
  """Require an explicit binding; there is no default deployment or global engine."""
  core = _CURRENT.get(None)
  if core is None:
    raise RuntimeError("Use 'with core.bind():' around InKCre operations")
  if core._closed:
    raise RuntimeError("This InKCre Core has been closed")
  return core


def extension_package(owner: type) -> str | None:
  """Generated classes inherit the package of their nearest extension base."""
  for base in owner.__mro__:
    root, _, module = base.__module__.partition(".")
    if root == "extensions":
      return module.partition(".")[0]
  return None


_PUBLISHER = ContextVar[str]("catalog_publisher")


@contextmanager
def publishing_extension(package: str) -> Generator[None]:
  token = _PUBLISHER.set(package)
  try:
    yield
  finally:
    _PUBLISHER.reset(token)


def publishes(owner: type) -> bool:
  """Loading old decoders leaves their classes registered even while disabled."""
  package = _PUBLISHER.get(None)
  return package is None or extension_package(owner) == package


def execution_scope(owner: type) -> AbstractContextManager[bool]:
  """Let a hosted Core reserve work. Standalone SDKs own their registered classes."""
  core = _CURRENT.get(None)
  if core is None or core.admit is None:
    return nullcontext(True)
  return core.admit(owner)


def can_execute(owner: type) -> bool:
  """Inspect a capability without retaining it across a subsequent await."""
  with execution_scope(owner) as admitted:
    return admitted


class Core:
  """Own SDK resources, or borrow an engine without taking its disposal authority.

  Binding is task-local and inherited by child tasks. Each operation still creates
  its own short-lived Unit of Work; sessions are never stored in the context.
  """

  def __init__(
    self,
    database: str | AsyncEngine,
    *,
    options: CoreOptions | None = None,
    pool_pre_ping: bool = False,
    pool_limit: int | None = None,
  ) -> None:
    self.options = options or CoreOptions()
    self._owns_engine = isinstance(database, str)
    if pool_limit is not None and (pool_limit < 1 or not self._owns_engine):
      raise ValueError("pool_limit requires a positive limit and a Core-owned engine")
    if isinstance(database, str):
      pool = {} if pool_limit is None else {"pool_size": pool_limit, "max_overflow": 0}
      self.engine = create_async_engine(
        database, pool_pre_ping=pool_pre_ping, hide_parameters=True, **pool
      )
    else:
      self.engine = database
    self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
    self.on_transaction: Callable[[AsyncSession], None] | None = None
    self.on_database_use: Callable[[], None] | None = None
    self.statement_sessions = (
      async_sessionmaker(
        self.engine.execution_options(isolation_level="AUTOCOMMIT"),
        expire_on_commit=False,
      )
      if self.engine.dialect.driver == "psycopg"
      else None
    )
    self.admit: Callable[[type], AbstractContextManager[bool]] | None = None
    self.inbounds: dict[str, PeerInbound] = {}
    self.outbounds: dict[str, PeerOutboundFactory] = {}
    self._confirmed_peer_publication: _ConfirmedPublication | None = None
    self.active_jobs: dict[int, _Execution] = {}
    self.accepting_jobs = False
    self.debug_writer: DebugWriter | None = None
    self.observability: ObservationRuntime | None = None
    self.telemetry: _Runtime | None = None
    self._closed = False

  @contextmanager
  def bind(self) -> Generator[Core, None, None]:
    """Bind this instance for an operation; nested bindings restore their caller."""
    if self._closed:
      raise RuntimeError("This InKCre Core has been closed")
    token = _CURRENT.set(self)
    try:
      yield self
    finally:
      _CURRENT.reset(token)

  async def aclose(self) -> None:
    """Drain this instance's workers and dispose only an engine it created."""
    if self._closed:
      return
    with self.bind():
      if self.active_jobs:
        from .business.job import JobManager

        await JobManager.shutdown()
      self.accepting_jobs = False
      self.inbounds.clear()
      self.outbounds.clear()
      from .libs.obsrv.telemetry import close_telemetry, observe_safely

      try:
        async with AsyncExitStack() as observers:
          observers.push_async_callback(observe_safely, close_telemetry)
          if self.observability is not None:
            observers.push_async_callback(observe_safely, self.observability.aclose)
          if self.debug_writer is not None:
            observers.push_async_callback(observe_safely, self.debug_writer.flush)
      finally:
        self.debug_writer = None
        self.observability = None
        if self._owns_engine:
          await self.engine.dispose()
        self._closed = True
