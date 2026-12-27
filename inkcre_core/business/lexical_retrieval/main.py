from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import typing

from aiohttp import ClientResponseError

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.peer.delegation import PeerCall
from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow, lexical_uow
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.lexical_retrieval import (
  LexicalBlockRef,
  LexicalEvidence,
  LexicalMatchSummary,
  LexicalMaintenanceDiagnostic,
  LexicalMaintenanceOptions,
  LexicalMaintenanceReport,
  LexicalProjection,
  LexicalProjectionCoverage,
  LexicalRetrievalMatch,
  LexicalRetrievalRequest,
  LexicalRetrievalResult,
  LexicalTarget,
  LexicalTargets,
  LexicalTargetsRequest,
)
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE, RankWindow
from inkcre_core.schemas.peer import PeerRef


logger = DiagnosticLogger(__name__)

LEXICAL_RETRIEVAL_CAPABILITY = "core.feature_retrieval.lexical.v1"
_EXCERPT_LIMIT = 280


class LexicalRetrievalError(RuntimeError):
  pass


class LexicalRetrievalDelegationError(LexicalRetrievalError):
  pass


class _ProjectionUnavailable(Exception):
  pass


@dataclass
class _ReportBuilder:
  diagnostic_limit: int
  indexed: int = 0
  unavailable: int = 0
  failed: int = 0
  deferred: int = 0
  diagnostics: list[LexicalMaintenanceDiagnostic] = field(default_factory=list, init=False)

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
    if len(self.diagnostics) < self.diagnostic_limit:
      self.diagnostics.append(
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
      diagnostics=tuple(self.diagnostics),
      next_after_block=next_after_block,
      rebuild_cutoff=rebuild_cutoff,
    )


class LexicalRetrievalManager:
  """Sole owner of lexical records, maintenance, ranking, and delegation."""

  peer_call = PeerCall(
    LEXICAL_RETRIEVAL_CAPABILITY, "Lexical retrieval", LexicalRetrievalDelegationError
  )

  @classmethod
  async def retrieve(
    cls,
    query: str,
    limit: int = 20,
    *,
    filters: BlockQueryFilters | None = None,
    route_to_peer: PeerRef | None = None,
    cursor: str | None = None,
  ) -> LexicalRetrievalResult:
    request = LexicalRetrievalRequest(
      query=query, limit=limit, filters=filters, cursor=cursor
    )
    return await cls.retrieve_page(request, route_to_peer)

  @classmethod
  async def retrieve_page(
    cls, request: LexicalRetrievalRequest, route_to_peer: PeerRef | None = None
  ) -> LexicalRetrievalResult:
    if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
      return await cls._search(request, request.window)

    return await cls.peer_call.result(
      route_to_peer,
      request.model_dump(mode="json", exclude_none=True),
      LexicalRetrievalResult,
    )

  @classmethod
  async def retrieve_local(
    cls,
    query: str,
    limit: int = 20,
    *,
    filters: BlockQueryFilters | None = None,
    cursor: str | None = None,
  ) -> LexicalRetrievalResult:
    return await cls.retrieve(query, limit, filters=filters, cursor=cursor)

  @classmethod
  async def _search(
    cls, request: LexicalRetrievalRequest | FeatureQuery, window: RankWindow
  ) -> LexicalRetrievalResult:
    limit = request.limit
    async with lexical_read_uow() as repository:
      rows = await repository.search(
        request.query, limit + 1, request.filters, offset=window.offset
      )
    return LexicalRetrievalResult(
      matches=tuple(cls._match(request.query, row) for row in rows[:limit]),
      next_cursor=window.next_cursor(limit, len(rows) > limit),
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

  @staticmethod
  def target_rules():
    return {
      name: reader.lexical_parts
      for name, reader in ResolverManager.RESOLVER_CLS.items()
      if reader.lexical_parts
    }

  @classmethod
  async def retrieve_targets(  # noqa: PLR0913
    cls,
    query: str,
    limit: int = 20,
    *,
    filters: BlockQueryFilters | None = None,
    compact: bool = False,
    matches_limit: int = 8,
    rank_evidence: bool = False,
    evidence_for: int | None = None,
    window: RankWindow | None = None,
  ) -> LexicalTargets:
    request = LexicalTargetsRequest(
      query=query, limit=limit, filters=filters, evidence_for=evidence_for
    )
    return await cls.target_page(
      request,
      compact=compact,
      matches_limit=matches_limit,
      rank_evidence=rank_evidence,
      window=window,
    )

  @classmethod
  async def target_page(
    cls,
    request: LexicalTargetsRequest | FeatureQuery,
    *,
    compact: bool,
    matches_limit: int,
    rank_evidence: bool = False,
    window: RankWindow | None = None,
  ) -> LexicalTargets:
    window = window or request.window
    limit, filters = request.limit, request.filters
    if not 1 <= matches_limit <= SEARCH_PAGE_SIZE:
      raise ValueError(f"matches_limit must be between 1 and {SEARCH_PAGE_SIZE}")
    if filters and filters.has_conditions:
      # Filtered search returns Blocks directly, each with at most one lexical record.
      raw = await cls._search(request, window)
      return LexicalTargets(
        next_cursor=raw.next_cursor,
        groups=tuple(
          LexicalTarget(
            block=m.block,
            label=m.label,
            matches_total=1,
            matches=(
              LexicalMatchSummary.model_validate(m, from_attributes=True) if compact else m,
            ),
          )
          for m in raw.matches
        ),
      )
    async with lexical_read_uow() as repository:
      rows = await repository.targets(
        request.query,
        limit + 1,
        cls.target_rules(),
        offset=window.offset,
        compact=compact,
        matches_limit=matches_limit,
        rank_evidence=rank_evidence,
        evidence_for=request.evidence_for,
      )
    groups = cls.group_rows(request.query, rows, compact=compact)
    return LexicalTargets(
      groups=groups[:limit], next_cursor=window.next_cursor(limit, len(groups) > limit)
    )

  @classmethod
  def group_rows(cls, normalized: str, rows, *, compact: bool) -> tuple[LexicalTarget, ...]:
    groups: dict[
      int, tuple[BlockModel, str, int, list[LexicalRetrievalMatch | LexicalMatchSummary]]
    ] = {}
    for row in rows:
      group = groups.setdefault(
        row.owner.id, (row.owner, row.owner_label or row.label, row.matches_total, [])
      )
      group[3].append(cls._match(normalized, row, compact=compact))
    return tuple(
      LexicalTarget(block=target, label=title, matches_total=total, matches=tuple(matches))
      for target, title, total, matches in groups.values()
    )

  @classmethod
  async def label_page(
    cls, filters: BlockQueryFilters, *, limit: int, after: int | None
  ) -> list[dict]:
    if not filters.has_conditions:
      raise ValueError("At least one Block filter is required")
    async with lexical_read_uow() as repository:
      return await repository.label_page(filters, limit=limit, after=after)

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
    # Hold only identities across pages, never media bytes or database transactions.
    pending: list[tuple[int, datetime.datetime]] = []
    while processed < options.max_records:
      async with lexical_uow() as repository:
        blocks, next_cursor, exhausted = await repository.candidate_page(
          cursor,
          min(options.scan_page_size, options.max_records - processed),
          rebuild_cutoff,
          include_shallow=materialize_missing,
        )
      cursor = next_cursor
      projections: list[LexicalProjection] = []
      for block, shallow in blocks:
        block_id = typing.cast(int, block.id)
        processed += 1
        try:
          if shallow:
            await cls._require_extraction_source(block)
            pending.append((block_id, block.updated_at))
            continue
          async with asyncio.timeout(None if materialize_missing else 5):
            projections.append(
              await cls._project(block, materialize_missing=materialize_missing)
            )
        except _ProjectionUnavailable as error:
          report.record(block_id, "unavailable", str(error))
        except ClientResponseError as error:
          # HTTP exceptions include the original (potentially signed) URL.
          report.record(block_id, "failed", f"http_{error.status}")
        except Exception as error:
          logger.exception("Lexical projection failed", extra={"block": block_id})
          report.record(block_id, "failed", type(error).__name__)
      if projections:
        try:
          async with lexical_uow() as repository:
            indexed = await repository.upsert(
              projections,
              replace_current=materialize_missing,
              rebuild_cutoff=rebuild_cutoff,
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
          if materialize_missing:
            pending.extend((p.block, p.block_updated_at) for p in projections if p.shallow)
      if pending and (exhausted or processed == options.max_records):
        await cls._materialize(pending)
        pending.clear()
        # Children have their own IDs. Use the remaining budget to index them.
        if exhausted and rebuild_cutoff is None:
          if processed < options.max_records:
            continue
          async with lexical_uow() as repository:
            exhausted = not await repository.has_missing_or_stale_projection(cursor)
      if exhausted:
        return report.build(None, rebuild_cutoff)
    return report.build(cursor, rebuild_cutoff)

  @staticmethod
  async def _require_extraction_source(block: BlockModel) -> None:
    """Check local handlers for another Peer's projection without reading media."""
    resolver = ResolverManager.RESOLVER_CLS.get(block.resolver)
    if resolver is None or not resolver.materializes_lexical_children:
      raise _ProjectionUnavailable("unsupported_lexical_text")
    if block.storage is not None:
      try:
        await StorageManager.get_storage_async(block.storage)
      except LookupError as error:
        raise _ProjectionUnavailable("storage_unavailable") from error

  @staticmethod
  async def _materialize(pending: list[tuple[int, datetime.datetime]]) -> None:
    for block_id, version in pending:
      async with lexical_uow() as repository:
        block = await repository.claim_materialization(block_id, version)
      if block is None:
        continue
      try:
        await ResolverManager.get(block).materialize_lexical_children()
      except Exception:
        logger.exception("Lexical child extraction failed", extra={"block": block_id})

  @classmethod
  async def _project(
    cls, block: BlockModel, *, materialize_missing: bool = True
  ) -> LexicalProjection:
    block_id = block.id
    if block_id is None:
      raise RuntimeError("Persisted lexical candidate is missing its ID")
    try:
      resolver = ResolverManager.get(block)
      metadata = block.file_metadata
      filename = metadata.filename if metadata else None
      # Lexical text can also supply the facts used for the label.
      text = await resolver.get_text(
        context="lexical",
        materialize_missing=materialize_missing
        and not resolver.materializes_lexical_children,
      )
      label = (filename or "").strip() or await resolver.get_label()
    except UnknownResolverError as error:
      raise _ProjectionUnavailable("unknown_resolver") from error
    except UnsupportedResolverCapability as error:
      raise _ProjectionUnavailable("unsupported_lexical_text") from error
    normalized_label = label.strip()
    normalized_text = text.strip() if text is not None and text.strip() else None
    if not normalized_label:
      raise _ProjectionUnavailable("empty_label")
    return LexicalProjection(
      block_id,
      block.updated_at,
      normalized_label,
      normalized_text,
      resolver.materializes_lexical_children,
    )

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
