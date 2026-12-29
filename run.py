"""Run API Service."""

import argparse
import asyncio
import contextlib
import datetime
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import time

import fastapi
import uvicorn
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from inkcre_core.libs.obsrv.main import setup_obsrv

from app.settings import settings
from app.access_log import access_log_config

logger = setup_obsrv(settings.obsrv)

SKIP_EXTENSION_START: bool = os.getenv("SKIP_EXTENSION_START", "").lower() in (
  "1",
  "true",
  "yes",
)

from fastapi.middleware.cors import CORSMiddleware
from app.core import CORE, CoreMiddleware
from app.routes.file import ROUTER as file_router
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
from app.routes.retrieval import PROGRAMS_INBOUNDS as retrieval_programs_inbounds
from app.routes.retrieval import ROUTER as retrieval_router
from app.routes.peer import ROUTER as peer_router
from app.routes.deployment_config import ROUTER as deployment_config_router
from app.routes.info_base import ROUTER as info_base_router
from app.routes.lexical_retrieval import PEER_INBOUND as lexical_retrieval_peer_inbound
from app.routes.lexical_retrieval import ROUTER as lexical_retrieval_router
from app.routes.lexical_retrieval import TARGETS_INBOUND as lexical_targets_inbound
from app.routes.organization import PEER_INBOUNDS as organization_peer_inbounds
from app.routes.organization import ROUTER as organization_router
from app.routes.semantic_retrieval import PEER_INBOUND as semantic_retrieval_peer_inbound
from app.routes.semantic_retrieval import ROUTER as semantic_retrieval_router
from app.routes.sink import ROUTER as sink_router
from app.routes.download import ROUTER as download_router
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
from app.business.sink import SinkManager

# Register the media and organization Job handlers in the serving Peer.
from inkcre_core.business.organization import jobs as organization_jobs  # noqa: F401
from app.middleware import LoggingMiddleware, require_peer_jwt
from app.observability import TelemetryMiddleware, initialize_telemetry
from inkcre_core.schemas.peer import PEER_EXECUTION_HEADER
from app.health import ReadinessProbe, check_database_readiness
from app.runtime import (
  ENVIRONMENT_UNCHANGED,
  RUNTIME_STATUS,
  RuntimePhase,
  configure_process_restart,
  process_restart_requested,
  request_process_restart,
)


from app.scheduler import (
  drain_scheduler,
  scheduler,
  start_scheduler,
  start_on_demand,
  with_trace_id,
)


_REQUEST_CONDITION = asyncio.Condition()
_PEER_EXECUTION_OPEN = True
_ACTIVE_PEER_REQUESTS = 0
_HEALTH_PATHS = {"/heartbeat", "/livez", "/readyz"}
_RETRY_HEADERS = {"Retry-After": "3"}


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

  with bootstrap_step("peer_registration"):
    await PeerManager.register_self()
    PeerManager.setup_builtin_outbounds()
    PeerManager.register_inbound(semantic_retrieval_peer_inbound)
    for inbound in retrieval_programs_inbounds:
      PeerManager.register_inbound(inbound)
    PeerManager.register_inbound(lexical_retrieval_peer_inbound)
    PeerManager.register_inbound(lexical_targets_inbound)
    for inbound in organization_peer_inbounds:
      PeerManager.register_inbound(inbound)
    PeerManager.register_inbound(extension_peer_inbound)
    PeerManager.register_inbound(observability_peer_inbound)

  await initialize_telemetry()

  with bootstrap_step("core_registration"):
    if settings.local_e5_query_directory:
      from inkcre_core.business.ai.dialects.multilingual_e5 import register_multilingual_e5

      register_multilingual_e5(Path(settings.local_e5_query_directory), query_only=True)
    register_core_resolvers()
    register_core_organization_behaviors()
    register_core_agent_tools()

  with bootstrap_step("storages"):
    await StorageManager.setup_builtin_storages_async()

  if not SKIP_EXTENSION_START:
    with bootstrap_step("extensions"):
      await EXTENSION_HOST.start_enabled(
        app, on_extension_completed=RUNTIME_STATUS.complete_extension
      )
  with bootstrap_step("source_types"):
    await SourceManager.sync_source_types_async()

  with bootstrap_step("sinks"):
    await SinkManager.startup(app, PeerManager.get_current_peer_ref())

  with bootstrap_step("job_types"):
    await JobManager.sync_job_types()
    JobManager.start()

  with bootstrap_step("peer_publication"):
    await PeerManager.refresh_self(settings.peer_lease_ttl_seconds)

  RUNTIME_STATUS.step = "scheduler"
  start_scheduler()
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
  if settings.scheduler_on_demand:
    app.state.demand_scheduler = start_on_demand(settings)
    return

  if settings.peer_lease_renew_interval_seconds > 0:
    scheduler.add_job(
      with_trace_id(
        "PeerManager.refresh_self", PeerManager.maintain_self, enable_backend=False
      ),
      "interval",
      seconds=settings.peer_lease_renew_interval_seconds,
      args=[settings.peer_lease_ttl_seconds],
      id="peer.refresh_self",
      replace_existing=True,
    )

  scheduler.add_job(
    with_trace_id("JobManager.check", JobManager.check, enable_backend=False),
    "interval",
    seconds=30,
    next_run_time=datetime.datetime.now(datetime.timezone.utc),
    id="jobs.check",
    replace_existing=True,
  )
  scheduler.add_job(
    with_trace_id("CronManager.check", CronManager.check, enable_backend=False),
    "interval",
    seconds=30,
    id="crons.check",
    replace_existing=True,
  )
  if settings.semantic_retrieval_maintenance_interval_seconds:
    from app.demand import maintain_semantic_index

    scheduler.add_job(
      with_trace_id(
        "semantic.maintain_automatic", maintain_semantic_index, enable_backend=False
      ),
      "interval",
      args=(settings,),
      seconds=settings.semantic_retrieval_maintenance_interval_seconds,
      next_run_time=datetime.datetime.now(datetime.timezone.utc),
      id="semantic.maintain_automatic",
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


async def prepare_extension_environment() -> bool:
  """Apply exact pins in a process isolated from the serving interpreter."""
  with tempfile.TemporaryDirectory(prefix="inkcre-extension-failures-") as directory:
    report = Path(directory) / "failures.json"
    process = await asyncio.create_subprocess_exec(
      sys.executable,
      "-m",
      "scripts.container",
      "_provision_extensions",
      str(report),
      start_new_session=True,
    )
    RUNTIME_STATUS.provisioning_progress_path = report.with_suffix(".progress")
    try:
      code = await process.wait()
    except asyncio.CancelledError:
      with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
      await process.wait()
      raise
    finally:
      RUNTIME_STATUS.provisioning_progress_path = None
    if code not in (0, ENVIRONMENT_UNCHANGED):
      raise RuntimeError(f"Extension environment preparation exited with status {code}")
    failures = json.loads(report.read_text(encoding="utf-8"))
    EXTENSION_HOST.startup_install_failures = {
      name: (version, reason) for name, (version, reason) in failures.items()
    }
  return code == 0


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

  RUNTIME_STATUS.extensions_completed = 0
  RUNTIME_STATUS.set(RuntimePhase.STARTING, "runtime_bootstrap_pending")
  try:
    if getattr(app.state, "prepare_extensions", False):
      with bootstrap_step("extension_environment"):
        changed = await prepare_extension_environment()
      if changed:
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

  # Retrieval Programs can run semantic and lexical statements in parallel.
  # Hold both checkouts briefly so the second uses a separate connection.
  try:
    async with asyncio.timeout(5), CORE.engine.connect(), CORE.engine.connect():
      pass
  except (SQLAlchemyError, TimeoutError):
    logger.warning("Could not warm retrieval database connections", exc_info=True)


@contextlib.asynccontextmanager
async def lifespan(app: fastapi.FastAPI):
  logger.info("Application startup")
  RUNTIME_STATUS.set(RuntimePhase.STARTING, "runtime_bootstrap_pending")
  app.state.demand_scheduler = None
  app.state.database_readiness = None
  app.state.database_readiness_probe = ReadinessProbe()
  app.state.database_probe = None
  bootstrap_task = asyncio.create_task(bootstrap_when_database_is_ready(app))

  try:
    yield
  finally:
    try:
      logger.info("Application shutdown")
      runtime_was_ready = RUNTIME_STATUS.ready
      RUNTIME_STATUS.set(RuntimePhase.STOPPING, "application_shutdown")
      app.state.database_readiness_probe.close()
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
      try:
        program = sys.modules.get("inkcre_core.business.retrieval_program")
        if program is not None:
          await program.close_retrieval_pool()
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
    database = getattr(request.app.state, "database_readiness", None)
    if (
      path == extension_peer_inbound.path
      and request.method == extension_peer_inbound.method
      and database is not None
      and database.ready
      and RUNTIME_STATUS.phase in {RuntimePhase.STARTING, RuntimePhase.FAILED}
    ):
      request.state.extension_startup = RUNTIME_STATUS.as_dict()
      return await call_next(request)
    return JSONResponse(
      status_code=503,
      content={"detail": "Peer runtime is not ready"},
      headers=_RETRY_HEADERS,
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
        headers=_RETRY_HEADERS,
      )
    _ACTIVE_PEER_REQUESTS += 1
  try:
    return await call_next(request)
  finally:
    async with _REQUEST_CONDITION:
      _ACTIVE_PEER_REQUESTS -= 1
      _REQUEST_CONDITION.notify_all()


api_app.add_middleware(LoggingMiddleware)
api_app.add_middleware(TelemetryMiddleware)

api_app.add_middleware(
  CORSMiddleware,
  allow_origins=["*"],
  allow_credentials=True,
  allow_methods=["*"],
  allow_headers=["*"],
  expose_headers=[PEER_EXECUTION_HEADER],
)


api_app.add_middleware(CoreMiddleware, core=CORE)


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


async def _probe_database_readiness(app: fastapi.FastAPI, timeout: float):
  checker = app.state.database_readiness_probe
  try:
    return await asyncio.wait_for(asyncio.to_thread(checker.check, timeout), timeout)
  except TimeoutError:
    checker.close()
    app.state.database_readiness_probe = ReadinessProbe()
    return None


@api_app.get("/readyz")
async def readiness(request: fastapi.Request) -> JSONResponse:
  """Report database and runtime compatibility without mutating either."""
  database = request.app.state.database_readiness
  database_status = {"status": "pending"}
  if RUNTIME_STATUS.ready:
    timeout = settings.readyz_timeout_seconds
    probe = getattr(request.app.state, "database_probe", None)
    if probe is None or probe.done():
      probe = asyncio.create_task(_probe_database_readiness(request.app, timeout))
      request.app.state.database_probe = probe
    # A disconnected HTTP client does not cancel the shared probe or its deadline.
    database = await asyncio.shield(probe)
    if database is None:
      database_status = {"status": "error", "reason": "probe_timeout"}
  runtime = RUNTIME_STATUS.as_dict()
  ready = database is not None and database.ready and RUNTIME_STATUS.ready
  return JSONResponse(
    status_code=200 if ready else 503,
    content={
      "status": "ready" if ready else "not_ready",
      "database": database.as_dict() if database is not None else database_status,
      "runtime": runtime,
    },
  )


core_router = fastapi.APIRouter(
  dependencies=[fastapi.Depends(require_peer_jwt)],
)

core_router.include_router(block_router)
core_router.include_router(file_router)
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
api_app.include_router(download_router)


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
    with listener.dup() as server_socket:
      await server.serve(sockets=[server_socket])


_STARTUP_INSTALL_FAILURES = "_INKCRE_STARTUP_INSTALL_FAILURES"


def main() -> None:
  failures = json.loads(os.environ.pop(_STARTUP_INSTALL_FAILURES, "{}"))
  EXTENSION_HOST.startup_install_failures = {
    name: (version, reason) for name, (version, reason) in failures.items()
  }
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
      os.environ["PEER_ID"] = str(settings.peer_id)
    asyncio.run(serve(args.host, args.port, listener))
    if process_restart_requested():
      argv = [argument for argument in sys.argv if argument != "--prepare-extensions"]
      if listener is not None:
        listener.set_inheritable(True)
      if EXTENSION_HOST.startup_install_failures:
        os.environ[_STARTUP_INSTALL_FAILURES] = json.dumps(
          EXTENSION_HOST.startup_install_failures
        )
      os.execv(sys.executable, [sys.executable, *argv])


if __name__ == "__main__":
  main()
