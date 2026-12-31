import asyncio
from collections.abc import Awaitable, Callable, Sequence
import typing
import uuid

import pydantic

from app.business import inventory
from app.business.extension import EXTENSION_HOST
from app.business.extension.state import ExtensionStateService, PeerExtension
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
from inkcre_core.schemas.cron import CronModel
from inkcre_core.schemas.info_base.query import PostgresInteger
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
# Resource IDs and cursors arrive as text. Sources still use PostgreSQL integer.
_SOURCE_ID = pydantic.TypeAdapter(
  typing.Annotated[PostgresInteger, pydantic.Field(gt=0, strict=False)] | None
)
LEXICAL_JOB_TYPES = {
  "maintain": LEXICAL_MAINTAIN_JOB_TYPE,
  "rebuild": LEXICAL_REBUILD_JOB_TYPE,
}
_LEXICAL_JOB_TYPES = {*LEXICAL_JOB_TYPES.values(), LEXICAL_AUTO_MAINTAIN_JOB_TYPE}
_SOURCE_JOB_TYPES = {SOURCE_COLLECT_JOB_TYPE, SOURCE_BACKFILL_JOB_TYPE}
_TELEGRAM_SOURCE = "extensions.telegram.source.Source"
_LEXICAL_FAILURES = {
  JobStatus.FAILED: ("job_failed", "Inspect the Core worker logs with this Job ID."),
  JobStatus.TIMED_OUT: (
    "timed_out",
    "The Job did not complete within its execution time limit.",
  ),
  JobStatus.ABORTED: ("aborted", "Job execution was cancelled."),
}


class JobFilters(pydantic.BaseModel, extra="forbid"):
  type: typing.Annotated[str, pydantic.Field(min_length=1, max_length=256)] | None = None
  status: JobStatus | None = None
  source: BigIntID | None = None


def _fields(*keys: str) -> Callable[[pydantic.BaseModel], dict]:
  include = set(keys)
  return lambda row: row.model_dump(mode="json", include=include)


def _record(*fields: str) -> Callable[[pydantic.BaseModel], dict]:
  return _fields("id", "created_at", "updated_at", *fields)


def _ints(value: object, *keys: str) -> dict:
  if not isinstance(value, dict):
    return {}
  return {key: value[key] for key in keys if type(value.get(key)) is int}


_cron_record = _record(
  "schedule", "enabled", "job_type", "job_timeout_seconds", "last_job", "last_scheduled_for"
)


def _source(row: SourceModel | inventory.SourceInfo) -> dict:
  result = inventory.SourceInfo.model_validate(row).model_dump(mode="json")
  result["registered_locally"] = SourceManager.has_source_type(row.type)
  if isinstance(row, SourceModel) and row.type == _TELEGRAM_SOURCE:
    config = _ints(row.config, "bound_user_id")
    if type(row.config.get("download_attachments")) is bool:
      config["download_attachments"] = row.config["download_attachments"]
    result["config"] = config
    result["state"] = _ints(row.state, "bot_id", "last_update_id")
  return result


def _parameters(job_type: str, value: dict) -> dict:
  if job_type in _SOURCE_JOB_TYPES:
    return _ints(value, "source")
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


def _diagnostics(entries: object, *, lexical: bool) -> list[dict]:
  if not isinstance(entries, (list, tuple)):
    return []
  result = []
  for entry in entries:
    if not isinstance(entry, dict):
      continue
    if lexical and entry.get("outcome") in ("unavailable", "failed"):
      known = (
        "unknown_resolver",
        "unsupported_lexical_text",
        "empty_label",
        "storage_unavailable",
      )
      reason = entry.get("reason")
      result.append(
        {
          **_ints(entry, "block"),
          "outcome": entry["outcome"],
          "reason": reason
          if reason in known or is_read_failure(reason)
          else "projection_failed",
        }
      )
    if not lexical and entry.get("scope") in (
      "primary",
      "materialization",
      "acknowledgement",
      "failure_notification",
    ):
      result.append({**_ints(entry, "update_id"), "scope": entry["scope"]})
  return result


_job_record = _fields(
  "id",
  "type",
  "status",
  "created_at",
  "started_at",
  "closed_at",
  "timeout_seconds",
  "abort_requested",
)


def job_view(row: JobModel) -> dict:
  result = _job_record(row)
  result["parameters"] = _parameters(row.type, row.parameters)
  state = row.state
  if row.type in _LEXICAL_JOB_TYPES:
    report = _ints(
      state, "indexed", "unavailable", "failed", "deferred", "next_after_block"
    )
    if "next_after_block" in state and state["next_after_block"] is None:
      report["next_after_block"] = None
    if "indexed" in report:
      report["diagnostics"] = _diagnostics(state.get("diagnostics"), lexical=True)
    result["state"] = report
    if failure := _LEXICAL_FAILURES.get(row.status):
      code, message = failure
      if (
        row.status == JobStatus.FAILED and state.get("failure_code") == "invalid_parameters"
      ):
        code = "invalid_parameters"
        message = "The worker rejected the stored parameters for this Job."
      result["failure"] = {"code": code, "message": message}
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
      "diagnostics": _diagnostics(state.get("diagnostics"), lexical=False),
    }
  if "error" in state:
    result["failure_details_recorded"] = True
  return result


def _cron(row: CronModel) -> dict:
  return {
    **_cron_record(row),
    "job_parameters": _parameters(row.job_type, row.job_parameters),
  }


_selection = _fields("peer_id", "distribution", "version", "enabled")


def _sink(row: SinkModel | inventory.SinkInfo) -> dict:
  return {
    **inventory.SinkInfo.model_validate(row).model_dump(mode="json"),
    "running_locally": row.id is not None and SinkManager.get_running(row.id) is not None,
  }


def _extension(row: PeerExtension) -> dict:
  selected = row.selection
  running = EXTENSION_HOST.running.get(row.name)
  return {
    "id": row.name,
    "nickname": row.nickname,
    "local_selection": _selection(selected) if selected is not None else None,
    "running_version_locally": running.selection.version if running is not None else None,
  }


def _peer(row: dict) -> dict:
  keys = ("id", "name", "application_version", "labels", "lease_active", "lease_expires_at")
  return {key: row[key] for key in keys}


def _page(rows: list[dict], cursor: int | str | uuid.UUID | None) -> dict:
  return {"results": rows, "next_cursor": str(cursor) if cursor is not None else None}


class _ListPage[Key, Row](typing.Protocol):
  async def __call__(
    self, *, limit: int, cursor: Key | None
  ) -> tuple[Sequence[Row], Key | None]: ...


type _Reader[Key] = Callable[[Key | None, Key | None, int], Awaitable[dict]]


def _reader[Key: (int, uuid.UUID), Row](
  get: Callable[[Key], Awaitable[Row | None]],
  page: _ListPage[Key, Row],
  project: Callable[[Row], dict],
) -> _Reader[Key]:
  """Bind both reads to the same row type and public field selection."""

  async def read(key: Key | None, cursor: Key | None, limit: int) -> dict:
    if key is None:
      rows, after = await page(limit=limit, cursor=cursor)
      return _page([project(row) for row in rows], after)
    try:
      row = await get(key)
    except SinkNotFoundError:
      row = None
    return _page([project(row)] if row is not None else [], None)

  return read


_read_peers = _reader(PeerManager.get_with_lease, PeerManager.list_with_leases, _peer)
_NUMERIC_READERS: dict[str, _Reader[int]] = {
  "sources": _reader(SourceManager.get, inventory.sources, _source),
  "crons": _reader(CronManager.get, CronManager.list_crons, _cron),
  "sinks": _reader(SinkManager.get, inventory.sinks, _sink),
  "jobs": _reader(JobManager.get, JobManager.list_jobs, job_view),
  "agents": _reader(
    AgentManager.get_definition,
    AgentManager.list_definitions,
    _record("name", "model", "tools"),
  ),
  "ai_models": _reader(
    AIManager.get_model,
    AIManager.list_models,
    _record("name", "provider", "native_model_id", "enabled", "capabilities"),
  ),
  "embedding_profiles": _reader(
    SemanticRetrievalManager.get_profile,
    SemanticRetrievalManager.list_profiles,
    _record("name", "ai_model", "dimensions"),
  ),
}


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
    extensions, next_cursor = await ExtensionStateService().peer_extensions(
      PeerManager.get_current_peer_ref(), name=id_, limit=limit, cursor=cursor
    )
    return _page([_extension(row) for row in extensions], next_cursor)

  if collection == "peers":
    return await _read_peers(
      uuid.UUID(id_) if id_ is not None else None,
      uuid.UUID(cursor) if cursor is not None else None,
      limit,
    )

  selector = _SOURCE_ID if collection == "sources" else _BIGINT
  after = selector.validate_python(cursor)
  if job_filters is not None:
    jobs, next_job = await JobManager.list_jobs(
      limit=limit,
      cursor=after,
      type_=job_filters.type,
      status=job_filters.status,
      source=job_filters.source,
    )
    return _page([job_view(row) for row in jobs], next_job)
  return await _NUMERIC_READERS[collection](selector.validate_python(id_), after, limit)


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
