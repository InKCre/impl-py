"""Bounded diagnostics for MCP envelopes. Never walk tool values or log messages."""

import asyncio
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from mcp.server.mcpserver.exceptions import (
  ResourceNotFoundError,
  ToolError,
  UnexpectedToolError,
)
from mcp_types import CallToolResult
from pydantic import ValidationError

from inkcre_core.business.source.resolver import SOURCE_SEARCH_METHOD
from inkcre_core.libs.obsrv.database_traffic import observe_database_bytes
from inkcre_core.libs.obsrv.telemetry import Operation, operation

from .contracts import QueryArguments


# A Source can choose its own code. Never export an open string, even one
# that looks like an identifier. Program results themselves are user data.
_CODES = frozenset(
  {
    "invalid_arguments",
    "invalid_continuation",
    "invalid_result",
    "failed",
    "not_found",
    "unavailable",
    "rejected",
    "budget",
    "rate_limited",
    "declined",
    "pending",
    "timeout",
    "authentication_failed",
    "unsupported_protocol",
    "permission_denied",
    "preflight",
    "runtime",
    "limit",
    "function_error",
    "busy",
    "session_conflict",
    "session_expired",
    "outcome_unknown",
  }
)
_BATCH_FIELDS = {
  "invoke_resolver_methods": "calls",
  "open_entities": "entities",
  "expand_entities": "entities",
  "read_blocks": "blocks",
  "resolver_methods": "blocks",
}
type Attributes = dict[str, str | int]
_Current = ContextVar[Attributes | None]("mcp_attributes", default=None)


def extension_reason(reason: str | None) -> None:
  if reason is not None:
    allowed = {
      "invalid_input",
      "unavailable_function",
      "rejected",
      "unexpected",
      "file_rejected",
      "password_required",
      "incorrect_password",
      "invalid_archive",
      "missing_file",
      "ambiguous_file",
      "file_size",
    }
    rejection_reason(reason if isinstance(reason, str) and reason in allowed else "other")


def rejection_reason(reason: str) -> None:
  """A fixed rule identifier supplied by the rejecting boundary, never its text."""
  attrs = _Current.get()
  if attrs is not None:
    attrs["reason"] = reason


def validation_reason(error: ValidationError) -> None:
  # Unknown keys and nested locations can contain arbitrary user input.
  allowed = {
    *QueryArguments.model_fields,
    "modes",
    "script",
    "summary",
    "password",
    "session",
    "blocks",
    "calls",
    "entities",
    "content",
    "collection",
    "job_filters",
    "operation",
    "continue_from_job",
    "from_block",
    "to_block",
    "max_hops",
    "direction",
    "resolvers",
  }
  for issue in error.errors(include_input=False, include_context=False, include_url=False):
    loc = issue["loc"]
    if loc and loc[0] in allowed:
      rejection_reason(f"invalid_{loc[0]}")
      return
  rejection_reason("schema")


def _query_method(arguments: dict) -> str:
  features = arguments.get("features")
  if (
    "reference" in arguments
    or arguments.get("target") == "media"
    or (
      isinstance(features, list)
      and any(
        name in ("shape", "duplicate", "words", "sound", "exact") for name in features
      )
    )
  ):
    return "media"
  if "query" not in arguments:
    return "labels" if arguments.get("labels_only") else "metadata"
  for feature in ("lexical", "semantic"):
    if arguments.get("features") == [feature]:
      return feature
  return "text"


def _code(error: Any) -> str:
  value = error.get("code", error.get("kind")) if isinstance(error, dict) else None
  return value if isinstance(value, str) and value in _CODES else "other"


class ToolSummary:
  def __init__(self, name: str, arguments: dict, attrs: Attributes):
    self.name = name
    self.attrs = attrs
    self.arguments = arguments
    self.failures: Counter[tuple[str, str]] = Counter()
    if name == "query":
      attrs["inkcre.retrieval.method"] = _query_method(arguments)
    if name in _BATCH_FIELDS:
      batch = arguments.get(_BATCH_FIELDS[name])
      if name == "resolver_methods" and not batch:
        batch = arguments.get("resolvers")
      if isinstance(batch, list):
        attrs["inkcre.mcp.batch_size"] = len(batch)
        if name == "invoke_resolver_methods":
          attrs["inkcre.mcp.label_count"] = sum(
            isinstance(call, dict) and call.get("method") == "get_label" for call in batch
          )

  def record(self, result: CallToolResult, observation: Operation) -> None:
    payload = result.structured_content or {}
    if result.is_error:
      self._tool_failure(payload)
      observation.outcome = "error"
      return

    if self.name == "run_retrieval_program":
      errors = [
        entry["feature_error"]
        for entry in payload.get("diagnostics", [])
        if isinstance(entry, dict) and isinstance(entry.get("feature_error"), dict)
      ]
      if errors:
        stage = errors[0].get("feature")
        _failure(
          self.attrs,
          stage if stage in ("lexical", "semantic") else "retrieval",
          _code(errors[0]),
          len(errors),
        )
        observation.outcome = "partial"
      return

    rows = payload.get("results")
    if isinstance(rows, list):
      self.attrs["inkcre.mcp.result_count"] = len(rows)
      if self.name in ("query", "meta_discover", "system_resources"):
        self.attrs["inkcre.mcp.next_page_count"] = int(bool(payload.get("next_cursor")))
      elif self.name == "expand_entities":
        self.attrs["inkcre.mcp.next_page_count"] = sum(
          bool(row.get("next_cursor")) for row in rows if isinstance(row, dict)
        )
      has_success = self._results(rows, payload)
      if not self.failures:
        self.attrs["inkcre.mcp.error_count"] = 0
      else:
        (stage, code), _ = self.failures.most_common(1)[0]
        _failure(self.attrs, stage, code, self.failures.total())
        if len(self.failures) > 1:
          self.attrs["inkcre.mcp.failures"] = ",".join(
            f"{stage}.{code}={count}"
            for (stage, code), count in self.failures.most_common(12)
          )
        observation.outcome = "partial" if has_success else "error"
    if self.name in ("query", "lexical_index_status"):
      coverage = payload.get("lexical_index_coverage", payload.get("coverage"))
      if isinstance(coverage, dict):
        for key in ("total", "missing_count", "stale_count"):
          if type(coverage.get(key)) is int:
            self.attrs[f"inkcre.mcp.{key}"] = coverage[key]

  def _tool_failure(self, payload: dict) -> None:
    code = _code(payload.get("error", payload))
    limit = payload.get("limit")
    if (
      code == "limit"
      and isinstance(limit, str)
      and limit
      in {
        "script_size",
        "output_size",
        "output_depth",
        "request_time",
        "worker_timeout",
        "turn_time",
        "feed_time",
        "memory",
        "graph_edges",
        "graph_expansions",
        "graph_depth",
        "projection_size",
        "snapshot_size",
        "result_count",
        "text_size",
      }
    ):
      self.attrs["reason"] = limit
    stage = "execution"
    if code in ("invalid_arguments", "invalid_continuation"):
      stage = "validation"
    elif self.name in ("run_extension_action", "query_extensions"):
      stage = "extension"
    elif self.name == "run_retrieval_program":
      stage = "program"
    _failure(self.attrs, stage, code)

  def _results(self, rows: list, payload: dict) -> bool:
    errors = payload.get("errors", [])
    if self.name == "query":
      return self._query_results(payload, errors)

    has_success = False
    for row in rows:
      if (
        self.name == "invoke_resolver_methods"
        and isinstance(row, dict)
        and row.get("method") == SOURCE_SEARCH_METHOD
      ):
        source = row.get("result")
        self._source_counts(source if isinstance(source, dict) else {})
        stage = "source"
      else:
        stage = "resolver" if self.name == "invoke_resolver_methods" else "item"
      if isinstance(row, dict) and "error" in row:
        self.failures[stage, _code(row["error"])] += 1
      else:
        has_success = True
    for error in errors:
      self.failures["item", _code(error.get("error"))] += 1
    return has_success

  def _query_results(self, payload: dict, errors: list) -> bool:
    for error in errors:
      feature = error.get("feature")
      stage = feature if feature in ("lexical", "semantic") else "retrieval"
      self.failures[stage, _code(error)] += 1
    # A completed branch with zero hits is still a success.
    features = self.arguments.get("features")
    has_success = self.arguments.get("include_info_base", True) and (
      not features or len(features) > len(errors)
    )
    if "lexical_index_coverage" in payload and payload["lexical_index_coverage"] is None:
      self.failures["coverage", "unavailable"] += 1
    for source in payload.get("source_results", []):
      self._source_counts(source)
      if "error" in source:
        self.failures["source", _code(source["error"])] += 1
      else:
        has_success = True
    return has_success

  def _source_counts(self, source: dict) -> None:
    hits = source.get("hits")
    for key, count in (
      ("source_count", 1),
      ("source_hit_count", len(hits) if isinstance(hits, list) else 0),
      ("next_page_count", int(bool(source.get("next_cursor")))),
      ("partial_count", int(source.get("coverage") == "partial")),
    ):
      attr = f"inkcre.mcp.{key}"
      self.attrs[attr] = int(self.attrs.get(attr, 0)) + count


def _failure(attrs: Attributes, stage: str, code: str, count: int = 1) -> None:
  attrs["inkcre.mcp.stage"] = stage
  attrs["inkcre.mcp.error_code"] = code
  attrs["inkcre.mcp.error_count"] = count


@contextmanager
def observe(name: str, attrs: Attributes) -> Generator[Operation, None, None]:
  """Include SDK rejections and crashes before the SDK turns them into replies."""
  with operation(name, attributes=attrs) as observation, observe_database_bytes(attrs):
    token = _Current.set(attrs)
    try:
      yield observation
    except asyncio.CancelledError:
      _failure(attrs, "execution", "cancelled")
      raise
    except Exception as exc:
      if isinstance(exc, ResourceNotFoundError):
        _failure(attrs, "resource", "not_found")
      elif attrs.get("inkcre.tool.id") == "unknown":
        _failure(attrs, "dispatch", "unknown_tool")
      elif (
        isinstance(exc, ToolError)
        and not isinstance(exc, UnexpectedToolError)
        and isinstance(exc.__cause__, ValidationError)
      ):
        _failure(attrs, "validation", "invalid_arguments")
        validation_reason(exc.__cause__)
      else:
        stage = "resource" if name == "mcp.resource" else "execution"
        cause = exc.__cause__ or exc
        _failure(
          attrs, stage, "timeout" if isinstance(cause, TimeoutError) else "unexpected"
        )
      raise
    finally:
      _Current.reset(token)
