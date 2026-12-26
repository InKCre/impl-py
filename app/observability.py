import asyncio

import pydantic

from inkcre_core.context import current_core
from inkcre_core.libs.obsrv.backends import LokiBackend, PostgreSQLBackend
from inkcre_core.libs.obsrv.database_traffic import install_pool_traffic_metrics
from inkcre_core.libs.obsrv.runtime import ObservationRuntime

from inkcre_core.business.deployment_config import (
  DeploymentConfigManager,
  DeploymentConfigService,
)
from app.settings import settings
from inkcre_core.schemas.observability import (
  CONFIG_KEY,
  CONFIG_SCHEMA,
  ObservabilityConfig,
  BACKEND_CONFIG_KEY,
  BACKEND_CONFIG_SCHEMA,
  ObservabilityBackendConfig,
)
from app.version import APPLICATION_VERSION
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.libs.obsrv.telemetry import start_telemetry
from inkcre_core.libs.obsrv.propagation import (
  extract_context as extract_context,
  inject_context as inject_context,
  submission_context as submission_context,
  submission_links as submission_links,
)


DeploymentConfigManager.register_schema(
  CONFIG_SCHEMA, ObservabilityConfig, keys=(CONFIG_KEY,)
)


DeploymentConfigManager.register_schema(
  BACKEND_CONFIG_SCHEMA, ObservabilityBackendConfig, keys=(BACKEND_CONFIG_KEY,)
)


async def initialize_telemetry() -> None:
  """Bind the selected recording/query backend; OTLP is an independent extra exit."""
  core = current_core()
  backend = None
  selected = "postgresql"
  error_message = None
  config = None
  try:
    async with asyncio.timeout(5):
      selection = await DeploymentConfigService.get(BACKEND_CONFIG_KEY)
      if selection is not None and not isinstance(selection, ObservabilityBackendConfig):
        raise ValueError("unexpected observability backend schema")
      selected = selection.backend if selection is not None else "postgresql"
      if selected == "loki" or settings.obsrv.telemetry_enabled:
        config = await DeploymentConfigService.get(CONFIG_KEY)
    if selected == "postgresql":
      backend = PostgreSQLBackend(core.sessions)
    else:
      if not isinstance(config, ObservabilityConfig) or settings.obsrv.loki_url is None:
        raise ValueError("external backend needs deployment identity and private URL")
      url = settings.obsrv.loki_url
      if url.username or url.password or url.query or url.fragment:
        raise ValueError("private Loki URL cannot contain credentials/query/fragment")
      headers = pydantic.TypeAdapter(dict[str, str]).validate_json(
        settings.obsrv.loki_headers.get_secret_value()
      )
      backend = LokiBackend(
        url=str(url), deployment_id=str(config.deployment_id), headers=headers
      )
  except Exception:
    error_message = "Observability configuration unavailable or incomplete"
  if core.observability is not None:
    await core.observability.aclose()
  core.observability = ObservationRuntime(
    backend,
    selected=selected,
    peer_id=str(core.options.peer_id),
    error=error_message,
    allow_external_content=settings.obsrv.external_content_enabled,
  )
  core.observability.caldav_conflict_privacy = settings.obsrv.caldav_conflict_privacy
  core.observability.start()
  if not settings.obsrv.telemetry_enabled:
    return
  if not isinstance(config, ObservabilityConfig):
    DiagnosticLogger().warning("Telemetry configuration unavailable")
    return
  attributes: dict[str, str] = {
    "inkcre.peer.id": str(settings.peer_id),
    "inkcre.deployment.id": str(config.deployment_id),
  }
  endpoints: dict[str, str] = {}
  if config.otlp_http_endpoints is not None:
    endpoints = config.otlp_http_endpoints.model_dump(mode="json", exclude_none=True)

  try:
    start_telemetry(
      enabled=True,
      service_version=APPLICATION_VERSION,
      resource_attributes=attributes,
      endpoints=endpoints,
    )
    install_pool_traffic_metrics(core.engine.sync_engine)
  except Exception as error:
    DiagnosticLogger().warning("Telemetry initialization failed (%s)", type(error).__name__)
