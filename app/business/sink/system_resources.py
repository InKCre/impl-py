import asyncio
import typing
import uuid

import pydantic

from app.business.extension import EXTENSION_HOST
from app.business.extension.state import (
  ExtensionParticipation,
  ExtensionStateService,
  InstalledExtension,
)
from inkcre_core.business.agent import AgentManager
from inkcre_core.business.ai import AIManager
from inkcre_core.business.cron import CronManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_AUTO_MAINTAIN_JOB_TYPE,
  LEXICAL_MAINTAIN_JOB_TYPE,
  LEXICAL_REBUILD_JOB_TYPE,
  LexicalRetrievalManager,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.business.source import SourceManager
from inkcre_core.business.source.job import (
  SOURCE_BACKFILL_JOB_TYPE,
  SOURCE_COLLECT_JOB_TYPE,
)
from inkcre_core.database_contract.jobs import (
  SEMANTIC_MAINTAIN,
  SEMANTIC_REBUILD,
  MEDIA_INTERPRETATION,
)
from inkcre_core.libs.obsrv.failure import FailureCategory
from inkcre_core.schemas.diagnostics import DiagnosticStage
from inkcre_core.schemas.cron import CronModel
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.info_base.read_failure import is_read_failure
from inkcre_core.schemas.sink import SinkModel
from inkcre_core.schemas.source import SourceModel

from .errors import SinkNotFoundError
from .main import SinkManager


ResourceCollection = typing.Literal[
  "sources",
  "jobs",
  "crons",
  "peers",
  "extensions",
  "sinks",
  "agents",
  "ai_models",
  "embedding_profiles",
]
ResourceID = typing.Annotated[str, pydantic.Field(min_length=1, max_length=256)]
BigIntID = typing.Annotated[int, pydantic.Field(gt=0, le=9223372036854775807)]
_BIGINT = pydantic.TypeAdapter(BigIntID | None)
LEXICAL_JOB_TYPES = {
  "maintain": LEXICAL_MAINTAIN_JOB_TYPE,
  "rebuild": LEXICAL_REBUILD_JOB_TYPE,
}
_LEXICAL_JOB_TYPES = {*LEXICAL_JOB_TYPES.values(), LEXICAL_AUTO_MAINTAIN_JOB_TYPE}
_SEMANTIC_JOB_TYPES = {SEMANTIC_MAINTAIN.id, SEMANTIC_REBUILD.id}
_MAINTENANCE = _LEXICAL_JOB_TYPES | _SEMANTIC_JOB_TYPES | {MEDIA_INTERPRETATION.id}
_SOURCE_JOB_TYPES = {SOURCE_COLLECT_JOB_TYPE, SOURCE_BACKFILL_JOB_TYPE}
_TELEGRAM_SOURCE = "extensions.telegram.source.Source"


class JobFilters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  type: typing.Annotated[str, pydantic.Field(min_length=1, max_length=256)] | None = None
  status: JobStatus | None = None
  source: BigIntID | None = None


def _fields(row: pydantic.BaseModel, *keys: str) -> dict:
  return row.model_dump(mode="json", include=set(keys))


def _ints(value: object, *keys: str) -> dict:
  if not isinstance(value, dict):
    return {}
  return {key: value[key] for key in keys if type(value.get(key)) is int}


def _source(row: SourceModel) -> dict:
  result = _fields(
    row, "id", "type", "nickname", "storage", "block", "created_at", "updated_at"
  )
  result["registered_locally"] = SourceManager.has_source_type(row.type)
  if row.type == _TELEGRAM_SOURCE:
    config = _ints(row.config, "bound_user_id")
    if type(row.config.get("download_attachments")) is bool:
      config["download_attachments"] = row.config["download_attachments"]
    result["config"] = config
    result["state"] = _ints(row.state, "bot_id", "last_update_id")
  return result


def _parameters(job_type: str, value: dict) -> dict:
  if job_type in _SOURCE_JOB_TYPES:
    return _ints(value, "source")
  if job_type in _SEMANTIC_JOB_TYPES:
    return {
      **_ints(value, "profile"),
      "options": _ints(
        value.get("options"),
        "max_embeddings",
        "scan_page_size",
        "batch_size",
        "diagnostic_limit",
      ),
    }
  if job_type in _LEXICAL_JOB_TYPES:
    return {
      "options": _ints(
        value.get("options"),
        "max_records",
        "scan_page_size",
        "diagnostic_limit",
        "after_block",
      )
    }
  return {}


_REASONS = (
  "unknown_resolver",
  "unsupported_lexical_text",
  "empty_label",
  "storage_unavailable",
  "unsupported_text",
  "vector_index_disabled",
  "awaiting_projection",
  "empty_projection",
  "failed",
  "partial",
  "budget",
  "rate_limited",
  "declined",
  "rejected",
  "decode_failed",
  "unavailable",
  "agent_not_locally_executable",
  "media_input_unavailable",
  "insufficient_evidence",
  "missing_interpretation_relation",
)
_STAGES = typing.get_args(DiagnosticStage)
_CATEGORIES = typing.get_args(FailureCategory)


def _entries(value: object) -> typing.Iterator[dict]:
  if isinstance(value, (list, tuple)):
    for entry in value:
      if isinstance(entry, dict):
        yield entry


def _reason(entry: dict) -> str:
  reason = entry.get("reason")
  return (
    reason
    if isinstance(reason, str) and (reason in _REASONS or is_read_failure(reason))
    else "projection_failed"
  )


def _source_diagnostics(entries: object) -> list[dict]:
  result = []
  for entry in _entries(entries):
    if entry.get("scope") in (
      "primary",
      "materialization",
      "acknowledgement",
      "failure_notification",
    ):
      result.append({**_ints(entry, "update_id"), "scope": entry["scope"]})
  return result


def _maintenance_examples(entries: object) -> list[dict]:
  result = []
  for entry in _entries(entries):
    if entry.get("outcome") not in ("unavailable", "failed", "no_output"):
      continue
    item = {**_ints(entry, "block"), "outcome": entry["outcome"], "reason": _reason(entry)}
    if entry.get("entity_type") in ("block", "relation"):
      item.update(_ints(entry, "entity"), entity_type=entry["entity_type"])
    if entry.get("modality") in ("image", "video", "audio"):
      item["modality"] = entry["modality"]
    result.append(item)
  return result


def _maintenance_report(state: dict) -> dict:
  # Persisted state may originate on a different Peer. Never forward free-form
  # reasons, exception types, request IDs, or arbitrary parameters to a Sink.
  report = _ints(
    state,
    "indexed",
    "embedded",
    "profile",
    "selected",
    "interpreted",
    "unavailable",
    "failed",
    "no_output",
    "deferred",
    "next_after_block",
    "diagnostics_omitted",
    "supplementary_failures",
  )
  if "next_after_block" in state and state["next_after_block"] is None:
    report["next_after_block"] = None
  if report:
    report["diagnostics"] = _maintenance_examples(state.get("diagnostics"))
  groups = []
  for entry in _entries(state.get("diagnostic_groups")):
    if (
      entry.get("outcome") not in ("unavailable", "failed", "no_output")
      or type(entry.get("count")) is not int
    ):
      continue
    group = {
      **_ints(entry, "count", "status", "retry_seconds"),
      "outcome": entry["outcome"],
      "reason": _reason(entry),
    }
    if entry.get("stage") in _STAGES:
      group["stage"] = entry["stage"]
    if entry.get("category") in _CATEGORIES:
      group["category"] = entry["category"]
    groups.append(group)
  if groups:
    report["diagnostic_groups"] = groups
  return report


def job_view(row: JobModel) -> dict:
  result = _fields(
    row,
    "id",
    "type",
    "status",
    "created_at",
    "started_at",
    "closed_at",
    "timeout_seconds",
    "abort_requested",
  )
  result["parameters"] = _parameters(row.type, row.parameters)
  state = row.state
  if row.type in _MAINTENANCE:
    result["state"] = _maintenance_report(state)
  elif row.type in _SOURCE_JOB_TYPES:
    result["state"] = {
      "counts": _ints(
        state.get("counts"),
        "saved",
        "partial",
        "unsupported",
        "unauthorized",
        "duplicates",
        "failed",
        "collected",
        "skipped",
      ),
      "diagnostics": _source_diagnostics(state.get("diagnostics")),
    }
  if row.status == JobStatus.FAILED:
    code = state.get("failure_code")
    if code == "invalid_parameters":
      failure = {
        "code": "invalid_parameters",
        "message": "The worker rejected the stored parameters for this Job.",
      }
    else:
      failure = {
        "code": "job_failed",
        "message": "Inspect the Core worker logs with this Job ID.",
      }
    result["failure"] = failure
  elif row.status == JobStatus.TIMED_OUT:
    result["failure"] = {
      "code": "timed_out",
      "message": "The Job did not complete within its execution time limit.",
    }
  elif row.status == JobStatus.ABORTED:
    result["failure"] = {"code": "aborted", "message": "Job execution was cancelled."}
  if row.status == JobStatus.FAILED and isinstance(details := state.get("failure"), dict):
    category = details.get("inkcre.failure.category")
    if category in _CATEGORIES:
      result["failure"]["category"] = category
    if type(status := details.get("inkcre.upstream.status")) is int:
      result["failure"]["status"] = status
  if "error" in state:
    result["failure_details_recorded"] = True
  return result


def _cron(row: CronModel) -> dict:
  return {
    **_fields(
      row,
      "id",
      "schedule",
      "enabled",
      "job_type",
      "job_timeout_seconds",
      "last_job",
      "last_scheduled_for",
      "created_at",
      "updated_at",
    ),
    "job_parameters": _parameters(row.job_type, row.job_parameters),
  }


def _sink(row: SinkModel) -> dict:
  return {
    **_fields(row, "id", "type", "nickname", "enabled"),
    "running_locally": row.id is not None and SinkManager.get_running(row.id) is not None,
  }


def _extension(row: InstalledExtension, selected: ExtensionParticipation | None) -> dict:
  running = EXTENSION_HOST.running.get(row.name)
  return {
    "id": row.name,
    "nickname": row.nickname,
    "local_selection": (
      _fields(selected, "peer_id", "distribution", "version", "enabled")
      if selected is not None
      else None
    ),
    "running_version_locally": running.version if running is not None else None,
  }


def _peer(row: dict) -> dict:
  keys = ("id", "name", "application_version", "labels", "lease_active", "lease_expires_at")
  return {key: row[key] for key in keys}


_NUMERIC_READERS: dict[
  str,
  tuple[
    typing.Callable[[int], typing.Awaitable[typing.Any]],
    typing.Callable[..., typing.Awaitable[tuple[typing.Sequence[typing.Any], int | None]]],
    typing.Callable[[typing.Any], dict],
  ],
] = {
  "sources": (SourceManager.get, SourceManager.list_sources, _source),
  "crons": (CronManager.get, CronManager.list_crons, _cron),
  "sinks": (SinkManager.get, SinkManager.page, _sink),
  "agents": (
    AgentManager.get_definition,
    AgentManager.list_definitions,
    lambda row: _fields(row, "id", "name", "model", "tools", "created_at", "updated_at"),
  ),
  "ai_models": (
    AIManager.get_model,
    AIManager.list_models,
    lambda row: _fields(
      row,
      "id",
      "name",
      "provider",
      "native_model_id",
      "enabled",
      "capabilities",
      "created_at",
      "updated_at",
    ),
  ),
  "embedding_profiles": (
    SemanticRetrievalManager.get_profile,
    SemanticRetrievalManager.list_profiles,
    lambda row: _fields(
      row, "id", "name", "ai_model", "dimensions", "created_at", "updated_at"
    ),
  ),
}


def _page(rows: list[dict], cursor: int | str | uuid.UUID | None) -> dict:
  return {"results": rows, "next_cursor": str(cursor) if cursor is not None else None}


async def read_system_resources(
  collection: ResourceCollection,
  *,
  id_: str | None,
  cursor: str | None,
  limit: int,
  job_filters: JobFilters | None,
) -> dict:
  if id_ is not None and (cursor is not None or job_filters is not None):
    raise ValueError("Use id by itself, or use cursor and filters for a list")
  if job_filters is not None and collection != "jobs":
    raise ValueError("Job filters apply only to jobs")

  if collection == "extensions":
    store = ExtensionStateService()
    if id_ is not None:
      extension = await store.get(id_)
      extensions, next_cursor = (extension,) if extension else (), None
    else:
      extensions, next_cursor = await store.page(limit=limit, cursor=cursor)
    if not extensions:
      return _page([], next_cursor)
    selections = await store.list_participations(
      PeerManager.get_current_peer_ref(), names=tuple(row.name for row in extensions)
    )
    selected = {row.name: row for row in selections}
    return _page(
      [_extension(row, selected.get(row.name)) for row in extensions], next_cursor
    )

  if collection == "peers":
    if id_ is not None:
      peer = await PeerManager.get_with_lease(uuid.UUID(id_))
      return _page([_peer(peer)] if peer else [], None)
    peers, next_peer = await PeerManager.list_with_leases(
      limit=limit, cursor=uuid.UUID(cursor) if cursor is not None else None
    )
    return _page([_peer(row) for row in peers], next_peer)

  numeric_id = _BIGINT.validate_python(id_)
  after = _BIGINT.validate_python(cursor)
  if collection == "jobs":
    if numeric_id is not None:
      job = await JobManager.get(numeric_id)
      return _page([job_view(job)] if job else [], None)
    filters = job_filters or JobFilters()
    jobs, next_job = await JobManager.list_jobs(
      limit=limit,
      cursor=after,
      type_=filters.type,
      status=filters.status,
      source=filters.source,
    )
    return _page([job_view(row) for row in jobs], next_job)

  get, page, project = _NUMERIC_READERS[collection]
  if numeric_id is not None:
    try:
      row = await get(numeric_id)
    except SinkNotFoundError:
      row = None
    return _page([project(row)] if row is not None else [], None)
  rows, next_id = await page(limit=limit, cursor=after)
  return _page([project(row) for row in rows], next_id)


async def lexical_job_status() -> dict:
  operations = {**LEXICAL_JOB_TYPES, "automatic": LEXICAL_AUTO_MAINTAIN_JOB_TYPE}
  jobs, coverage = await asyncio.gather(
    JobManager.recent_by_type(tuple(operations.values())),
    LexicalRetrievalManager.projection_coverage(),
  )

  def by_operation(job_type: str) -> dict:
    rows = jobs.get(job_type, [])
    return {
      "latest": job_view(rows[0]) if rows else None,
      "pending": next(
        (job_view(row) for row in rows if row.status == JobStatus.PENDING), None
      ),
      "running": next(
        (job_view(row) for row in rows if row.status == JobStatus.RUNNING), None
      ),
      "job_type_installed": job_type in jobs,
    }

  return {
    **{name: by_operation(job_type) for name, job_type in operations.items()},
    "coverage": coverage.model_dump(mode="json"),
    "has_missing_or_stale_projection": coverage.missing or coverage.stale,
  }
