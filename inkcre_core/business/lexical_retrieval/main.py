from __future__ import annotations

import asyncio
from dataclasses import dataclass
import datetime
import logging
import typing

import pydantic

from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.persistence.lexical_retrieval.uow import lexical_uow
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.lexical_retrieval import (
  LexicalBlockRef,
  LexicalEvidence,
  LexicalMatchSummary,
  LexicalMaintenanceDiagnostic,
  LexicalMaintenanceOptions,
  LexicalMaintenanceReport,
  LexicalProjectionCoverage,
  LexicalRetrievalMatch,
  LexicalRetrievalRequest,
  LexicalRetrievalResult,
  LexicalTarget,
  LexicalTargets,
)
from inkcre_core.schemas.peer import PeerProtocolRequest, PeerProtocolResponse, PeerRef


logger = logging.getLogger(__name__)

LEXICAL_RETRIEVAL_CAPABILITY = "core.feature_retrieval.lexical.v1"
_EXCERPT_LIMIT = 280


class LexicalRetrievalError(RuntimeError):
  pass


class LexicalRetrievalDelegationError(LexicalRetrievalError):
  pass


class _ProjectionUnavailable(Exception):
  pass


@dataclass(frozen=True)
class _Projection:
  block: int
  block_updated_at: datetime.datetime
  label: str
  text: str | None


@dataclass
class _ReportBuilder:
  diagnostic_limit: int
  indexed: int = 0
  unavailable: int = 0
  failed: int = 0
  deferred: int = 0
  diagnostics: list[LexicalMaintenanceDiagnostic] | None = None

  def __post_init__(self) -> None:
    self.diagnostics = []

  def record(
    self,
    block: int,
    outcome: typing.Literal["unavailable", "failed"],
    reason: str,
  ) -> None:
    if outcome == "unavailable":
      self.unavailable += 1
    else:
      self.failed += 1
    diagnostics = typing.cast(list[LexicalMaintenanceDiagnostic], self.diagnostics)
    if len(diagnostics) < self.diagnostic_limit:
      diagnostics.append(
        LexicalMaintenanceDiagnostic(block=block, outcome=outcome, reason=reason)
      )

  def build(
    self, next_after_block: int | None, rebuild_cutoff: datetime.datetime | None
  ) -> LexicalMaintenanceReport:
    return LexicalMaintenanceReport(
      indexed=self.indexed,
      unavailable=self.unavailable,
      failed=self.failed,
      deferred=self.deferred,
      diagnostics=tuple(self.diagnostics or ()),
      next_after_block=next_after_block,
      rebuild_cutoff=rebuild_cutoff,
    )


class LexicalRetrievalManager:
  """Sole owner of lexical records, maintenance, ranking, and delegation."""

  @classmethod
  async def retrieve(
    cls,
    query: str,
    limit: int = 20,
    *,
    filters: BlockQueryFilters | None = None,
    route_to_peer: PeerRef | None = None,
  ) -> LexicalRetrievalResult:
    request = LexicalRetrievalRequest(query=query, limit=limit, filters=filters)
    if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
      return await cls.retrieve_local(request.query, request.limit, filters=request.filters)

    payload = PeerProtocolRequest(
      body=typing.cast(typing.Any, request.model_dump(mode="json", exclude_none=True))
    )
    result = await PeerManager.delegate(
      LEXICAL_RETRIEVAL_CAPABILITY,
      typing.cast(typing.Any, payload.model_dump(mode="json", exclude_unset=True)),
      route_to_peer=route_to_peer,
    )
    try:
      response = PeerProtocolResponse.model_validate(result)
      if response.status != 200 or "body" not in response.model_fields_set:
        raise LexicalRetrievalDelegationError(
          f"Lexical retrieval Peer returned HTTP {response.status}"
        )
      return LexicalRetrievalResult.model_validate(response.body)
    except pydantic.ValidationError as error:
      raise LexicalRetrievalDelegationError(
        "Lexical retrieval Peer returned an invalid response"
      ) from error

  @classmethod
  async def retrieve_local(
    cls, query: str, limit: int = 20, *, filters: BlockQueryFilters | None = None
  ) -> LexicalRetrievalResult:
    request = LexicalRetrievalRequest(query=query, limit=limit, filters=filters)
    normalized = request.query.strip()
    async with lexical_uow() as repository:
      rows = await repository.search(normalized, request.limit, request.filters)

    return LexicalRetrievalResult(
      matches=tuple(cls._match(normalized, row) for row in rows)
    )

  @classmethod
  def _match(cls, normalized: str, row, *, compact: bool = False):
    if compact:
      block = LexicalBlockRef(id=row.id, resolver=row.kind)
      model = LexicalMatchSummary
    else:
      block = row.BlockModel
      model = LexicalRetrievalMatch
    return model(
      block=block,
      label=row.label,
      excerpt=cls._excerpt(row.label, row.text, normalized),
      evidence=typing.cast(LexicalEvidence, row.evidence),
      rank=float(row.rank),
    )

  @classmethod
  async def retrieve_targets(
    cls,
    query: str,
    limit: int = 20,
    *,
    filters: BlockQueryFilters | None = None,
    compact: bool = False,
  ) -> LexicalTargets:
    request = LexicalRetrievalRequest(query=query, limit=limit, filters=filters)
    if filters and filters.has_conditions:
      raw = await cls.retrieve_local(request.query, request.limit, filters=filters)
      return LexicalTargets(
        groups=tuple(
          LexicalTarget(
            block=m.block,
            label=m.label,
            matches=(
              LexicalMatchSummary.model_validate(m, from_attributes=True) if compact else m,
            ),
          )
          for m in raw.matches
        )
      )
    rules = {
      name: reader.lexical_parts
      for name, reader in ResolverManager.RESOLVER_CLS.items()
      if reader.lexical_parts
    }
    normalized = request.query.strip()
    async with lexical_uow() as repository:
      rows = await repository.targets(normalized, request.limit, rules, compact=compact)
    groups: dict[
      int, tuple[BlockModel, str, list[LexicalRetrievalMatch | LexicalMatchSummary]]
    ] = {}
    for row in rows:
      group = groups.setdefault(row.owner.id, (row.owner, row.owner_label or row.label, []))
      group[2].append(cls._match(normalized, row, compact=compact))
    return LexicalTargets(
      groups=tuple(
        LexicalTarget(block=target, label=title, matches=tuple(matches))
        for target, title, matches in groups.values()
      )
    )

  @classmethod
  async def projection_coverage(
    cls, filters: BlockQueryFilters | None = None
  ) -> LexicalProjectionCoverage:
    async with lexical_uow() as repository:
      return await repository.projection_coverage(filters)

  @classmethod
  async def has_missing_or_stale_projection(cls) -> bool:
    async with lexical_uow() as repository:
      return await repository.has_missing_or_stale_projection()

  @classmethod
  async def maintain(
    cls,
    options: LexicalMaintenanceOptions | None = None,
    *,
    materialize_missing: bool = True,
  ) -> LexicalMaintenanceReport:
    return await cls._maintain(
      options or LexicalMaintenanceOptions(),
      rebuild_cutoff=None,
      materialize_missing=materialize_missing,
    )

  @classmethod
  async def rebuild(
    cls,
    options: LexicalMaintenanceOptions | None = None,
  ) -> LexicalMaintenanceReport:
    options = options or LexicalMaintenanceOptions()
    cutoff = options.rebuild_cutoff
    if cutoff is None:
      if options.after_block:
        raise ValueError("A rebuild continuation requires its original cutoff")
      async with lexical_uow() as repository:
        cutoff = await repository.database_now()
    return await cls._maintain(options, rebuild_cutoff=cutoff, materialize_missing=True)

  @classmethod
  async def _maintain(
    cls,
    options: LexicalMaintenanceOptions,
    *,
    rebuild_cutoff: datetime.datetime | None,
    materialize_missing: bool,
  ) -> LexicalMaintenanceReport:
    report = _ReportBuilder(options.diagnostic_limit)
    cursor = options.after_block
    processed = 0
    while processed < options.max_records:
      async with lexical_uow() as repository:
        blocks, next_cursor, exhausted = await repository.candidate_page(
          cursor,
          min(options.scan_page_size, options.max_records - processed),
          rebuild_cutoff,
        )
      cursor = next_cursor
      projections: list[_Projection] = []
      for block in blocks:
        block_id = typing.cast(int, block.id)
        processed += 1
        try:
          async with asyncio.timeout(None if materialize_missing else 5):
            projections.append(
              await cls._project(block, materialize_missing=materialize_missing)
            )
        except _ProjectionUnavailable as error:
          report.record(block_id, "unavailable", str(error))
        except Exception as error:
          logger.exception("Lexical projection failed", extra={"block": block_id})
          report.record(block_id, "failed", type(error).__name__)
      if projections:
        try:
          async with lexical_uow() as repository:
            indexed = await repository.upsert(
              [
                {
                  "block": projection.block,
                  "projected_block_updated_at": projection.block_updated_at,
                  "label": projection.label,
                  "text": projection.text,
                }
                for projection in projections
              ],
              replace_current=materialize_missing,
            )
        except Exception as error:
          logger.exception(
            "Lexical projection batch upsert failed",
            extra={"batch_size": len(projections)},
          )
          for projection in projections:
            report.record(projection.block, "failed", type(error).__name__)
        else:
          report.indexed += indexed
          report.deferred += len(projections) - indexed
      if exhausted:
        return report.build(None, rebuild_cutoff)
    return report.build(cursor, rebuild_cutoff)

  @classmethod
  async def _project(
    cls, block: BlockModel, *, materialize_missing: bool = True
  ) -> _Projection:
    block_id = block.id
    if block_id is None:
      raise RuntimeError("Persisted lexical candidate is missing its ID")
    try:
      resolver = ResolverManager.get(block)
      label = await resolver.get_label()
      text = await resolver.get_text(
        context="lexical", materialize_missing=materialize_missing
      )
    except UnknownResolverError as error:
      raise _ProjectionUnavailable("unknown_resolver") from error
    except UnsupportedResolverCapability as error:
      raise _ProjectionUnavailable("unsupported_lexical_text") from error
    normalized_label = label.strip()
    normalized_text = text.strip() if text is not None and text.strip() else None
    if not normalized_label:
      raise _ProjectionUnavailable("empty_label")
    return _Projection(block_id, block.updated_at, normalized_label, normalized_text)

  @staticmethod
  def _excerpt(label: str, text: str | None, query: str) -> str:
    source = text or label
    folded_source = source.casefold()
    needle = query.casefold()
    position = folded_source.find(needle)
    if position < 0:
      positions = [
        candidate
        for term in query.split()
        if (candidate := folded_source.find(term.casefold())) >= 0
      ]
      position = min(positions, default=0)
    start = max(0, position - _EXCERPT_LIMIT // 3)
    end = min(len(source), start + _EXCERPT_LIMIT)
    prefix = "…" if start else ""
    suffix = "…" if end < len(source) else ""
    return f"{prefix}{source[start:end]}{suffix}"
