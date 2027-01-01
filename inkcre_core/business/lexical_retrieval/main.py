from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import typing

from inkcre_core.business.info_base.read_failure import report_read_failure
from inkcre_core.business.diagnostics import Diagnostics, DiagnosticContext
from inkcre_core.libs.obsrv.failure import describe_failure
from inkcre_core.libs.obsrv.telemetry import operation
from inkcre_core.business.info_base.storage.remote import reuse_storage_reads
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.persistence.lexical_retrieval.uow import (
  lexical_read_uow,
  lexical_uow,
  store_projections,
)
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
from inkcre_core.schemas.pagination import (
  DEFAULT_MATCHES_LIMIT,
  DEFAULT_SEARCH_LIMIT,
  SEARCH_PAGE_SIZE,
  RankWindow,
)


_EXCERPT_LIMIT = 280
# Leave time for the final storage read and page commit before the 900s job limit.
_AUTOMATIC_BATCH_SECONDS = 600
_AUTOMATIC_PROJECTION_SECONDS = 30


class LexicalRetrievalError(RuntimeError):
  pass


class _ProjectionUnavailable(Exception):
  pass


@dataclass
class _ReportBuilder:
  diagnostic_limit: int
  indexed: int = 0
  deferred: int = 0
  supplementary_failures: int = 0
  diagnostics: Diagnostics[LexicalMaintenanceDiagnostic] = field(init=False)

  def __post_init__(self) -> None:
    self.diagnostics = Diagnostics(self.diagnostic_limit)

  def record(
    self,
    block: int,
    outcome: typing.Literal["unavailable", "failed"],
    reason: str,
    context: DiagnosticContext = DiagnosticContext("lexical.project"),
  ) -> None:
    if outcome == "failed" and context.stage in ("lexical.extract", "lexical.filename"):
      self.supplementary_failures += 1
    self.diagnostics.add(
      LexicalMaintenanceDiagnostic(block=block, outcome=outcome, reason=reason),
      context,
    )

  def build(
    self, next_after_block: int | None, rebuild_cutoff: datetime.datetime | None
  ) -> LexicalMaintenanceReport:
    return LexicalMaintenanceReport(
      indexed=self.indexed,
      unavailable=self.diagnostics.count("unavailable"),
      failed=self.diagnostics.count("failed") - self.supplementary_failures,
      supplementary_failures=self.supplementary_failures,
      deferred=self.deferred,
      diagnostics=self.diagnostics.examples,
      diagnostic_groups=self.diagnostics.groups,
      diagnostics_omitted=self.diagnostics.omitted,
      next_after_block=next_after_block,
      rebuild_cutoff=rebuild_cutoff,
    )


class LexicalRetrievalManager:
  """Sole owner of lexical records, maintenance and ranking."""

  @classmethod
  async def retrieve_local(
    cls,
    query: str,
    limit: int = DEFAULT_SEARCH_LIMIT,
    *,
    filters: BlockQueryFilters | None = None,
    cursor: str | None = None,
  ) -> LexicalRetrievalResult:
    request = LexicalRetrievalRequest(
      query=query, limit=limit, filters=filters, cursor=cursor
    )
    return await cls._search(request.query, request.filters, request.window)

  @classmethod
  async def _search(
    cls, query: str, filters: BlockQueryFilters | None, window: RankWindow
  ) -> LexicalRetrievalResult:
    async with lexical_read_uow() as repository:
      rows = await repository.search(
        query, window.fetch_size, filters, offset=window.offset
      )

    page, cursor = window.page(rows)
    return LexicalRetrievalResult(
      matches=tuple(cls._match(query, row) for row in page),
      next_cursor=cursor,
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
    limit: int = DEFAULT_SEARCH_LIMIT,
    *,
    filters: BlockQueryFilters | None = None,
    compact: bool = False,
    matches_limit: int = DEFAULT_MATCHES_LIMIT,
    rank_evidence: bool = False,
    individual: bool = False,
    evidence_for: int | None = None,
    window: RankWindow | None = None,
  ) -> LexicalTargets:
    request = LexicalTargetsRequest(
      query=query, limit=limit, filters=filters, evidence_for=evidence_for
    )
    window = window or request.window
    if not 1 <= matches_limit <= SEARCH_PAGE_SIZE:
      raise ValueError(f"matches_limit must be between 1 and {SEARCH_PAGE_SIZE}")
    if individual or (filters and filters.has_conditions):
      raw = await cls._search(request.query, filters, window)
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
        window.fetch_size,
        cls.target_rules(),
        offset=window.offset,
        compact=compact,
        matches_limit=matches_limit,
        rank_evidence=rank_evidence,
        evidence_for=evidence_for,
      )
    groups, cursor = window.grouped_page(rows, key=lambda row: row.owner.id)
    return LexicalTargets(
      groups=tuple(cls.target(request.query, group, compact=compact) for group in groups),
      next_cursor=cursor,
    )

  @classmethod
  def target(cls, normalized: str, rows, *, compact: bool) -> LexicalTarget:
    first = rows[0]
    return LexicalTarget(
      block=first.owner,
      label=first.owner_label or first.label,
      matches_total=first.matches_total,
      matches=tuple(cls._match(normalized, row, compact=compact) for row in rows),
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
  @reuse_storage_reads()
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
    loop = asyncio.get_running_loop()
    deadline = None if materialize_missing else loop.time() + _AUTOMATIC_BATCH_SECONDS
    # Hold only identities across pages, never media bytes or database transactions.
    pending: list[tuple[int, datetime.datetime]] = []
    while processed < options.max_records:
      async with lexical_uow() as repository:
        blocks, next_cursor, exhausted = await repository.candidate_page(
          cursor,
          min(options.scan_page_size, options.max_records - processed),
          rebuild_cutoff,
          automatic=not materialize_missing,
        )
      projections: list[LexicalProjection] = []
      filenames: list[LexicalProjection] = []
      for block, shallow in blocks:
        if deadline is not None and processed and loop.time() >= deadline:
          # Commit this partial page before continuing at the last attempted ID.
          break
        block_id = typing.cast(int, block.id)
        cursor = block_id
        processed += 1
        try:
          if shallow:
            await cls._require_extraction_source(block)
            pending.append((block_id, block.updated_at))
            continue
          async with asyncio.timeout(
            None if materialize_missing else _AUTOMATIC_PROJECTION_SECONDS
          ):
            projections.append(
              await cls._project(block, materialize_missing=materialize_missing)
            )
          continue
        except _ProjectionUnavailable as error:
          report.record(block_id, "unavailable", str(error))
        except Exception as error:
          reason = report_read_failure("lexical.project", error, entity=("block", block_id))
          report.record(
            block_id,
            "failed",
            reason or type(error).__name__,
            DiagnosticContext("lexical.project", describe_failure(error)),
          )
        finally:
          # A candidate page holds every Block until it is fully consumed.
          block.release_hydrated_content()
        if filename := block.filename:
          filenames.append(
            LexicalProjection(block_id, block.updated_at, filename, None, False)
          )
      if filenames:
        try:
          with operation("lexical.filename"):
            await store_projections(
              filenames, replace_current=False, rebuild_cutoff=None, content_pending=True
            )
        except Exception as error:
          context = DiagnosticContext("lexical.filename", describe_failure(error))
          for item in filenames:
            report.record(item.block, "failed", "failed", context)
      if projections:
        try:
          with operation("lexical.store"):
            indexed = await store_projections(
              projections,
              replace_current=materialize_missing,
              rebuild_cutoff=rebuild_cutoff,
            )
        except Exception as error:
          context = DiagnosticContext("lexical.store", describe_failure(error))
          for projection in projections:
            report.record(
              projection.block,
              "failed",
              type(error).__name__,
              context,
            )
        else:
          report.indexed += indexed
          report.deferred += len(projections) - indexed
          if materialize_missing:
            pending.extend((p.block, p.block_updated_at) for p in projections if p.shallow)
      if cursor != next_cursor:
        return report.build(cursor, rebuild_cutoff)
      if pending and (exhausted or processed == options.max_records):
        await cls._materialize(pending, report)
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
  async def _materialize(
    pending: list[tuple[int, datetime.datetime]], report: _ReportBuilder
  ) -> None:
    for block_id, version in pending:
      async with lexical_uow() as repository:
        block = await repository.claim_materialization(block_id, version)
      if block is None:
        continue
      try:
        await ResolverManager.get(block).get_text(
          context="lexical", materialize_missing=True
        )
      except Exception as error:
        reason = report_read_failure("lexical.extract", error, entity=("block", block_id))
        report.record(
          block_id,
          "failed",
          reason or "failed",
          DiagnosticContext("lexical.extract", describe_failure(error)),
        )

  @classmethod
  async def _project(
    cls, block: BlockModel, *, materialize_missing: bool = True
  ) -> LexicalProjection:
    block_id = block.id
    if block_id is None:
      raise RuntimeError("Persisted lexical candidate is missing its ID")
    try:
      resolver = ResolverManager.get(block)
      label = block.filename or await resolver.get_label()
      text = await resolver.get_text(
        context="lexical",
        materialize_missing=materialize_missing
        and not resolver.materializes_lexical_children,
      )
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
