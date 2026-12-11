"""Run API Service."""

import argparse
import asyncio
import contextlib
import datetime
import os
import signal
import socket
import sys
import time

import fastapi
import uvicorn
from fastapi.responses import JSONResponse, RedirectResponse

# Setup logging
from inkcre_core.libs.obsrv.main import setup_obsrv

from app.settings import settings
from app.access_log import access_log_config

logger = setup_obsrv(settings.obsrv)
# Setup logging end

# Load flags
SKIP_EXTENSION_START: bool = os.getenv("SKIP_EXTENSION_START", "").lower() in (
  "1",
  "true",
  "yes",
)
# Load flags end

from fastapi.middleware.cors import CORSMiddleware
from app.core import CORE, CoreMiddleware
from app.routes.block import ROUTER as block_router
from app.routes.relation import ROUTER as relation_router
from app.routes.extension import PEER_INBOUND as extension_peer_inbound
from app.routes.extension import ROUTER as extension_router
from app.routes.source import ROUTER as source_router
from app.routes.job import ROUTER as job_router
from app.routes.cron import ROUTER as cron_router
from app.routes.agent import ROUTER as agent_router
from app.routes.ai import ROUTER as ai_router
from app.routes.entities import ROUTER as entities_router
from app.routes.resolver import ROUTER as resolver_router
from app.routes.graph_navigation import ROUTER as graph_navigation_router
from app.routes.retrieval import ROUTER as retrieval_router
from app.routes.peer import ROUTER as peer_router
from app.routes.deployment_config import ROUTER as deployment_config_router
from app.routes.info_base import ROUTER as info_base_router
from app.routes.lexical_retrieval import PEER_INBOUND as lexical_retrieval_peer_inbound
from app.routes.lexical_retrieval import ROUTER as lexical_retrieval_router
from app.routes.organization import PEER_INBOUNDS as organization_peer_inbounds
from app.routes.organization import ROUTER as organization_router
from app.routes.semantic_retrieval import PEER_INBOUND as semantic_retrieval_peer_inbound
from app.routes.semantic_retrieval import ROUTER as semantic_retrieval_router
from app.routes.sink import ROUTER as sink_router
from app.routes.telemetry import ROUTER as telemetry_router
from app.routes.observability import (
  ROUTER as observability_router,
  PEER_INBOUND as observability_peer_inbound,
)
from inkcre_core.business.source import SourceManager
from inkcre_core.business.cron import CronManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval.job import (
  schedule_automatic_lexical_maintenance,
)
from app.business.extension import EXTENSION_HOST
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.ai import AIManager
from app.business.sink import SinkManager

# Import core-owned Job contracts before their catalog is synchronized.
from inkcre_core.business.organization_job import MediaInterpretationJobHandler  # noqa: F401

# Import independent Organization Job contracts before catalog synchronization.
from inkcre_core.business.organization.jobs import (  # noqa: F401
  AutomaticVideoOrganizationJobHandler,
  DuplicateAssertionJobHandler,
  EvidenceStanceJobHandler,
  ExistingReferentAnchoringJobHandler,
  ExplicitVideoOrganizationJobHandler,
  RefinementJobHandler,
  RuminationJobHandler,
  SupersessionJobHandler,
  SynthesisJobHandler,
)
from app.middleware import LoggingMiddleware, require_peer_jwt
from app.observability import TelemetryMiddleware, initialize_telemetry
from inkcre_core.schemas.peer import PEER_EXECUTION_HEADER
from app.health import check_database_readiness
from app.runtime import (
  RUNTIME_STATUS,
  RuntimePhase,
  configure_process_restart,
  process_restart_requested,
  request_process_restart,
)


# Import scheduler
from app.scheduler import drain_scheduler, scheduler, start_scheduler, with_trace_id


_REQUEST_CONDITION = asyncio.Condition()
_PEER_EXECUTION_OPEN = True
_ACTIVE_PEER_REQUESTS = 0
_HEALTH_PATHS = {"/heartbeat", "/livez", "/readyz"}


async def pause_peer_execution() -> None:
  """Drain Core work before a shared Python environment can be changed."""
  global _PEER_EXECUTION_OPEN
  async with _REQUEST_CONDITION:
    _PEER_EXECUTION_OPEN = False
    await _REQUEST_CONDITION.wait_for(lambda: _ACTIVE_PEER_REQUESTS == 0)
  if scheduler.running:
    scheduler.pause()
  await JobManager.shutdown()
  await drain_scheduler()
  await SinkManager.shutdown()
  await EXTENSION_HOST.close_running_for_environment_application()


EXTENSION_HOST.pause_peer_execution = pause_peer_execution


@contextlib.contextmanager
def bootstrap_step(step: str):
  """Expose the current startup step and measure its actual elapsed time."""
  RUNTIME_STATUS.step = step
  started = time.perf_counter()
  try:
    yield
  finally:
    logger.info(
      "Runtime bootstrap step %s finished in %.3fs",
      step,
      time.perf_counter() - started,
    )


async def bootstrap_runtime(app: fastapi.FastAPI) -> None:
  """Initialize database-backed runtime services after migrations are ready."""
  from inkcre_core.business.info_base.resolver import register_core_resolvers
  from inkcre_core.business.agent import register_core_agent_tools
  from inkcre_core.business.organization import register_core_organization_behaviors
  from inkcre_core.business.info_base.storage import StorageManager

  # Register this Peer first so extension enablement can resolve its identity.
  with bootstrap_step("peer_registration"):
    await PeerManager.register_self()
    PeerManager.setup_builtin_outbounds()
    PeerManager.register_inbound(semantic_retrieval_peer_inbound)
    PeerManager.register_inbound(lexical_retrieval_peer_inbound)
    for inbound in organization_peer_inbounds:
      PeerManager.register_inbound(inbound)
    PeerManager.register_inbound(extension_peer_inbound)
    PeerManager.register_inbound(observability_peer_inbound)

  await initialize_telemetry()

  # Core decoders exist independently of installed/enabled extensions.
  with bootstrap_step("core_registration"):
    register_core_resolvers()
    register_core_organization_behaviors()
    register_core_agent_tools()

  # Setup built-in storage instances
  with bootstrap_step("storages"):
    await StorageManager.setup_builtin_storages_async()

  if not SKIP_EXTENSION_START:
    with bootstrap_step("extensions"):
      await EXTENSION_HOST.start_enabled(app)
  with bootstrap_step("source_types"):
    await SourceManager.sync_source_types_async()

  # Extensions may register Sink types, but persisted instances run only by intent.
  with bootstrap_step("sinks"):
    await SinkManager.startup(app, PeerManager.get_current_peer_ref())

  with bootstrap_step("job_types"):
    await JobManager.sync_job_types()
    JobManager.start()

  with bootstrap_step("ai_dialects"):
    await AIManager.sync_dialects_async()

  # Publish only after every provider route and runtime-owned capability is ready.
  with bootstrap_step("peer_publication"):
    await PeerManager.refresh_self(settings.peer_lease_ttl_seconds)

  RUNTIME_STATUS.step = "scheduler"
  start_scheduler()

  if settings.peer_lease_renew_interval_seconds > 0:
    scheduler.add_job(
      with_trace_id(
        "PeerManager.refresh_self", PeerManager.refresh_self, enable_backend=False
      ),
      "interval",
      seconds=settings.peer_lease_renew_interval_seconds,
      args=[settings.peer_lease_ttl_seconds],
      id="peer.refresh_self",
      replace_existing=True,
    )

  # Peer-local timers only wake the database-owned Cron and Job lifecycles.
  scheduler.add_job(
    with_trace_id("JobManager.check", JobManager.check, enable_backend=False),
    "interval",
    seconds=30,
    next_run_time=datetime.datetime.now(datetime.timezone.utc),
    id="jobs.check",
    replace_existing=True,
  )
  scheduler.add_job(
    with_trace_id(
      "JobManager.check_abort_requests",
      JobManager.check_abort_requests,
      enable_backend=False,
    ),
    "interval",
    seconds=2,
    id="jobs.check_abort_requests",
    replace_existing=True,
  )
  scheduler.add_job(
    with_trace_id("CronManager.check", CronManager.check, enable_backend=False),
    "interval",
    seconds=30,
    id="crons.check",
    replace_existing=True,
  )
  if settings.lexical_maintenance_interval_seconds:
    scheduler.add_job(
      with_trace_id(
        "lexical.maintain_automatic",
        schedule_automatic_lexical_maintenance,
        enable_backend=False,
      ),
      "interval",
      seconds=settings.lexical_maintenance_interval_seconds,
      next_run_time=datetime.datetime.now(datetime.timezone.utc),
      id="lexical.maintain_automatic",
      replace_existing=True,
    )


async def prepare_extension_environment() -> None:
  """Apply exact pins in a process isolated from the serving interpreter."""
  process = await asyncio.create_subprocess_exec(
    sys.executable,
    "-m",
    "scripts.container",
    "_provision_extensions",
    start_new_session=True,
  )
  try:
    code = await process.wait()
  except asyncio.CancelledError:
    with contextlib.suppress(ProcessLookupError):
      os.killpg(process.pid, signal.SIGTERM)
    await process.wait()
    raise
  if code != 0:
    raise RuntimeError(f"Extension environment preparation exited with status {code}")


async def bootstrap_when_database_is_ready(app: fastapi.FastAPI) -> None:
  """Wait for a migrated database, then initialize the runtime once."""
  retry_seconds = float(os.getenv("RUNTIME_BOOTSTRAP_RETRY_SECONDS", "5"))

  while True:
    database = await asyncio.to_thread(check_database_readiness)
    app.state.database_readiness = database
    if database.ready:
      break
    RUNTIME_STATUS.set(RuntimePhase.WAITING_FOR_DATABASE, database.reason)
    await asyncio.sleep(retry_seconds)

  RUNTIME_STATUS.set(RuntimePhase.STARTING, "runtime_bootstrap_pending")
  try:
    if getattr(app.state, "prepare_extensions", False):
      with bootstrap_step("extension_environment"):
        await prepare_extension_environment()
      # The new interpreter will load the prepared environment from disk.
      request_process_restart()
      return
    await bootstrap_runtime(app)
  except Exception:
    RUNTIME_STATUS.set(
      RuntimePhase.FAILED, "runtime_bootstrap_failed", step=RUNTIME_STATUS.step
    )
    logger.exception("Runtime bootstrap failed")
    return

  RUNTIME_STATUS.set(RuntimePhase.READY, "ready")
  logger.info("Runtime bootstrap completed")


@contextlib.asynccontextmanager
async def lifespan(app: fastapi.FastAPI):
  logger.info("Application startup")
  RUNTIME_STATUS.set(RuntimePhase.STARTING, "runtime_bootstrap_pending")
  app.state.database_readiness = None
  bootstrap_task = asyncio.create_task(bootstrap_when_database_is_ready(app))

  try:
    yield
  finally:
    try:
      logger.info("Application shutdown")
      runtime_was_ready = RUNTIME_STATUS.ready
      RUNTIME_STATUS.set(RuntimePhase.STOPPING, "application_shutdown")
      bootstrap_task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await bootstrap_task
      if scheduler.running:
        scheduler.pause()
      await JobManager.shutdown()
      await drain_scheduler()
      await SinkManager.shutdown()
      await EXTENSION_HOST.close_running()
      if scheduler.running:
        scheduler.shutdown(wait=True)
      if runtime_was_ready:
        await PeerManager.clear_self_lease()
    finally:
      await CORE.aclose()


api_app = fastapi.FastAPI(title="InKCre", lifespan=lifespan)


@api_app.middleware("http")
async def peer_execution_gate(request: fastapi.Request, call_next):
  """Reject new work while a Python environment application is in progress."""
  global _ACTIVE_PEER_REQUESTS
  path = request.url.path
  if path in _HEALTH_PATHS:
    return await call_next(request)
  if not RUNTIME_STATUS.ready:
    return JSONResponse(
      status_code=503,
      content={"detail": "Peer runtime is not ready"},
    )
  control_path = path.startswith("/extension-management/") or path.startswith(
    "/extensions/"
  )
  if control_path:
    return await call_next(request)
  async with _REQUEST_CONDITION:
    if not _PEER_EXECUTION_OPEN:
      return JSONResponse(
        status_code=503,
        content={"detail": "Peer execution is paused for Python environment application"},
      )
    _ACTIVE_PEER_REQUESTS += 1
  try:
    return await call_next(request)
  finally:
    async with _REQUEST_CONDITION:
      _ACTIVE_PEER_REQUESTS -= 1
      _REQUEST_CONDITION.notify_all()


# 添加日志中间件
api_app.add_middleware(LoggingMiddleware)
api_app.add_middleware(TelemetryMiddleware)

# 添加CORS中间件以支持跨域请求
api_app.add_middleware(
  CORSMiddleware,
  allow_origins=["*"],  # 在生产环境中应该设置为具体的域名
  allow_credentials=True,
  allow_methods=["*"],  # 允许所有HTTP方法
  allow_headers=["*"],  # 允许所有请求头
  expose_headers=[PEER_EXECUTION_HEADER],
)


# Bind outer request middleware and lifespan to the same owned instance.
api_app.add_middleware(CoreMiddleware, core=CORE)


# Set up routes
@api_app.api_route(
  "/.well-known/caldav",
  methods=["GET", "HEAD", "OPTIONS", "PROPFIND"],
  include_in_schema=False,
)
async def discover_caldav(request: fastapi.Request) -> RedirectResponse:
  if "inkcre/caldav" not in EXTENSION_HOST.running:
    raise fastapi.HTTPException(status_code=404)
  root_path = request.scope.get("root_path", "").rstrip("/")
  return RedirectResponse(
    f"{root_path}/caldav/", status_code=307, headers={"Cache-Control": "no-cache"}
  )


@api_app.get("/livez")
def liveness() -> dict[str, str]:
  """Report process liveness without checking dependencies."""
  return {"status": "ok"}


api_app.get("/heartbeat", include_in_schema=False)(liveness)


@api_app.get("/readyz")
async def readiness(request: fastapi.Request) -> JSONResponse:
  """Report database and runtime compatibility without mutating either."""
  # Report the last bootstrap observation while the dependency check is in flight.
  database = request.app.state.database_readiness
  if RUNTIME_STATUS.ready:
    database = await asyncio.to_thread(check_database_readiness)
  runtime = RUNTIME_STATUS.as_dict()
  ready = database is not None and database.ready and RUNTIME_STATUS.ready
  return JSONResponse(
    status_code=200 if ready else 503,
    content={
      "status": "ready" if ready else "not_ready",
      "database": database.as_dict() if database is not None else {"status": "pending"},
      "runtime": runtime,
    },
  )


core_router = fastapi.APIRouter(
  dependencies=[fastapi.Depends(require_peer_jwt)],
)

core_router.include_router(block_router)
core_router.include_router(relation_router)
core_router.include_router(extension_router)
core_router.include_router(source_router)
core_router.include_router(job_router)
core_router.include_router(cron_router)
core_router.include_router(agent_router)
core_router.include_router(ai_router)
core_router.include_router(entities_router)
core_router.include_router(resolver_router)
core_router.include_router(graph_navigation_router)
core_router.include_router(retrieval_router)
core_router.include_router(peer_router)
core_router.include_router(deployment_config_router)
core_router.include_router(info_base_router)
core_router.include_router(organization_router)
core_router.include_router(semantic_retrieval_router)
core_router.include_router(lexical_retrieval_router)
core_router.include_router(sink_router)
core_router.include_router(telemetry_router)
core_router.include_router(observability_router)
api_app.include_router(core_router)


async def serve(host: str, port: int, listener: socket.socket | None = None) -> None:
  server = uvicorn.Server(
    uvicorn.Config(api_app, host=host, port=port, log_config=access_log_config())
  )

  def request_exit() -> None:
    server.should_exit = True

  configure_process_restart(request_exit)
  if listener is None:
    await server.serve()
  else:
    # Uvicorn closes its copy on shutdown. Keep the original for the next exec.
    with listener.dup() as server_socket:
      await server.serve(sockets=[server_socket])


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--host", default=settings.host)
  parser.add_argument("--port", type=int, default=settings.port)
  parser.add_argument("--fd", type=int, help=argparse.SUPPRESS)
  parser.add_argument("--prepare-extensions", action="store_true", help=argparse.SUPPRESS)
  args = parser.parse_args()
  api_app.state.prepare_extensions = args.prepare_extensions
  with contextlib.ExitStack() as stack:
    listener = None
    if args.fd is not None:
      listener = stack.enter_context(socket.socket(fileno=args.fd))
      listener.set_inheritable(False)
      # Keep the effective Peer identity across preparation and a fresh interpreter.
      os.environ["PEER_ID"] = str(settings.peer_id)
    asyncio.run(serve(args.host, args.port, listener))
    if process_restart_requested():
      argv = [argument for argument in sys.argv if argument != "--prepare-extensions"]
      if listener is not None:
        listener.set_inheritable(True)
      os.execv(sys.executable, [sys.executable, *argv])


if __name__ == "__main__":
  main()
