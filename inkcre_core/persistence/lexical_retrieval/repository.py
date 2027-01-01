import datetime
import typing

import sqlalchemy
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.orm import aliased
import sqlmodel
from sqlmodel import col

from inkcre_core.context import current_core
from inkcre_core.persistence.discovery import metadata_page
from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.pagination import DEFAULT_MATCHES_LIMIT
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.lexical_retrieval import (
  BlockLexicalRecordModel,
  LexicalProjection,
  LexicalProjectionCoverage,
)


def _content_pending():
  # Older Peers replace updated_at but cannot clear a marker they predate.
  record = BlockLexicalRecordModel
  return col(record.content_pending_at) == col(record.updated_at)


class LexicalRepository(Repository):
  def _matching(self, normalized: str, filters: BlockQueryFilters | None):
    literal_pattern = f"%{self._escape_like(normalized)}%"

    vector = col(BlockLexicalRecordModel.search_vector)
    query_terms = sqlalchemy.func.plainto_tsquery("simple", normalized)
    label_exact = (
      sqlalchemy.func.lower(col(BlockLexicalRecordModel.label)) == normalized.lower()
    )
    label_substring = col(BlockLexicalRecordModel.label).ilike(literal_pattern, escape="\\")
    text_substring = col(BlockLexicalRecordModel.text).ilike(literal_pattern, escape="\\")
    term_match = vector.op("@@")(query_terms)
    if len(normalized.split(maxsplit=1)) > 1:
      term_match = sqlalchemy.or_(term_match, self._word_substrings(normalized))
    evidence = sqlalchemy.case(
      (label_exact, "label_exact"),
      (label_substring, "label_substring"),
      (text_substring, "text_substring"),
      else_="terms",
    ).label("evidence")
    evidence_class = sqlalchemy.case(
      (label_exact, 4.0),
      (label_substring, 3.0),
      (text_substring, 2.0),
      else_=1.0,
    )
    term_rank = sqlalchemy.func.ts_rank_cd(vector, query_terms)
    rank = (evidence_class + term_rank).label("rank")

    statement = (
      sqlalchemy.select(
        BlockModel,
        col(BlockLexicalRecordModel.label),
        col(BlockLexicalRecordModel.text),
        evidence,
        rank,
      )
      .join(
        BlockLexicalRecordModel,
        col(BlockLexicalRecordModel.block) == col(BlockModel.id),
      )
      .where(
        *block_predicates(filters),
        sqlalchemy.func.coalesce(
          col(BlockLexicalRecordModel.projected_block_updated_at)
          == col(BlockModel.updated_at),
          col(BlockLexicalRecordModel.updated_at) >= col(BlockModel.updated_at),
        ),
        sqlalchemy.or_(
          label_exact,
          label_substring,
          text_substring,
          term_match,
        ),
      )
    )
    order = (
      sqlalchemy.desc(evidence_class),
      sqlalchemy.desc(term_rank),
      col(BlockModel.id),
    )
    return statement, evidence, rank, order

  async def search(
    self,
    normalized: str,
    limit: int,
    filters: BlockQueryFilters | None = None,
    *,
    offset: int = 0,
  ):
    statement, _, _, order = self._matching(normalized, filters)
    return (
      await self._session.execute(statement.order_by(*order).offset(offset).limit(limit))
    ).all()

  def target_items(
    self,
    normalized: str,
    rules: dict[str, dict[str, tuple[dict[str, str], int]]],
    filters: BlockQueryFilters | None = None,
  ):
    """Rank lightweight ids before hydration. A shared part keeps its own identity."""
    statement, evidence, rank, order = self._matching(normalized, filters)
    hit = statement.with_only_columns(
      col(BlockModel.id).label("id"),
      col(BlockModel.resolver).label("kind"),
      evidence,
      rank,
      sqlalchemy.func.row_number().over(order_by=order).label("pos"),
    ).cte("hit")
    return self.owned_items(hit, rules, filters, "items")

  @staticmethod
  def owned_items(hit, rules, filters, name: str):
    """Apply Resolver ownership equally to lexical and vector candidates."""
    if filters and filters.has_conditions:
      # Exact Block filters do not follow representation or body relations.
      return sqlalchemy.select(
        hit, hit.c.id.label("target"), sqlalchemy.literal(0).label("priority")
      ).cte(name)
    owner = aliased(BlockModel, name="owner")
    binding = sqlalchemy.table(
      "feature_bindings",
      sqlalchemy.column("owner", sqlalchemy.Integer),
      sqlalchemy.column("part", sqlalchemy.Integer),
      sqlalchemy.column("role", sqlalchemy.Text),
      sqlalchemy.column("fields", JSONB),
      schema="inkcre_internal",
    )
    fields = binding.c.fields
    # The common relation points from a readable representation to the original.
    preferences = [(binding.c.role == "core.representation.original", 1)]
    for resolver, parts in rules.items():
      for part, (pattern, preference) in parts.items():
        preferences.append(
          (
            sqlalchemy.and_(
              col(owner.resolver) == resolver,
              hit.c.kind == part,
              fields.op("@>")(sqlalchemy.literal(pattern, type_=JSONB)),
            ),
            preference,
          )
        )
    claims = (
      sqlalchemy.select(
        hit.c.id,
        col(owner.id).label("target"),
        sqlalchemy.case(*preferences).label("priority"),
      )
      .select_from(hit)
      .join(binding, binding.c.part == hit.c.id)
      .join(owner, col(owner.id) == binding.c.owner)
      .subquery()
    )
    unique = (
      sqlalchemy.select(
        claims.c.id,
        sqlalchemy.func.min(claims.c.target).label("target"),
        sqlalchemy.func.min(claims.c.priority).label("priority"),
      )
      .where(claims.c.priority.is_not(None))
      .group_by(claims.c.id)
      .having(sqlalchemy.func.min(claims.c.target) == sqlalchemy.func.max(claims.c.target))
      .subquery()
    )
    return (
      sqlalchemy.select(
        hit,
        sqlalchemy.func.coalesce(unique.c.target, hit.c.id).label("target"),
        sqlalchemy.func.coalesce(unique.c.priority, 0).label("priority"),
      )
      .outerjoin(unique, hit.c.id == unique.c.id)
      .cte(name)
    )

  @staticmethod
  def target_order(items):
    return sqlalchemy.select(
      items.c.target,
      sqlalchemy.func.min(items.c.pos).label("best"),
      sqlalchemy.func.count().label("matches_total"),
    ).group_by(items.c.target)

  async def targets(  # noqa: PLR0913
    self,
    normalized: str,
    limit: int,
    rules: dict[str, dict[str, tuple[dict[str, str], int]]],
    *,
    compact: bool,
    offset: int = 0,
    matches_limit: int = DEFAULT_MATCHES_LIMIT,
    rank_evidence: bool = False,
    evidence_for: int | None = None,
  ):
    items = self.target_items(normalized, rules)
    if evidence_for is not None:
      # Page the matching representations themselves, not another set of owners.
      items = (
        sqlalchemy.select(
          items.c.id,
          items.c.kind,
          items.c.evidence,
          items.c.rank,
          items.c.pos,
          items.c.id.label("target"),
          items.c.priority,
        )
        .where(items.c.target == evidence_for)
        .cte("evidence_hits")
      )
    targets = self.target_order(items)
    selected = targets.order_by("best").offset(offset).limit(limit).subquery()
    query, display_order = self.target_details(
      items,
      selected,
      compact=compact,
      matches_limit=matches_limit,
      rank_evidence=rank_evidence,
    )

    query = query.order_by(selected.c.best, *display_order)
    return (await self._session.execute(query)).all()

  @staticmethod
  def target_details(
    items, selected, *, compact: bool, matches_limit: int, rank_evidence: bool
  ):
    """Keep non-lexical winners when the selected page is a fused ranking."""
    owner = aliased(BlockModel, name="owner")
    matches = (
      sqlalchemy.select(items)
      .where(items.c.target == selected.c.target)
      .correlate(selected)
      .order_by(items.c.pos)
      .limit(matches_limit)
      .lateral()
    )
    display_order = (
      (matches.c.pos,) if rank_evidence else (matches.c.priority, matches.c.pos)
    )
    label = aliased(BlockLexicalRecordModel)
    query = (
      sqlalchemy.select(
        owner,
        col(label.label).label("owner_label"),
        col(BlockLexicalRecordModel.label),
        col(BlockLexicalRecordModel.text),
        matches.c.evidence,
        matches.c.rank,
        selected.c.matches_total,
      )
      .select_from(selected)
      .outerjoin(matches, matches.c.target == selected.c.target)
      .outerjoin(owner, col(owner.id) == selected.c.target)
      .outerjoin(
        label,
        sqlalchemy.and_(
          col(label.block) == selected.c.target,
          col(label.projected_block_updated_at) == col(owner.updated_at),
        ),
      )
      .outerjoin(
        BlockLexicalRecordModel, col(BlockLexicalRecordModel.block) == matches.c.id
      )
    )
    # The hit already carries the version-checked identity. Only full evidence
    # needs a second join to the blocks table for the matching body.
    if compact:
      query = query.add_columns(matches.c.id, matches.c.kind)
    else:
      query = query.add_columns(BlockModel).join(
        BlockModel, col(BlockModel.id) == matches.c.id
      )
    return query, display_order

  async def candidate_page(
    self,
    cursor: int,
    page_size: int,
    rebuild_cutoff: datetime.datetime | None,
    *,
    automatic: bool,
  ) -> tuple[list[tuple[BlockModel, bool]], int, bool]:
    key = col(BlockModel.id)
    statement = self._candidates(
      rebuild_cutoff, automatic=automatic, include_shallow=not automatic
    ).where(key > cursor)
    result = await self._session.execute(statement.order_by(key).limit(page_size + 1))
    candidates = [(block, bool(shallow)) for block, shallow in result]
    blocks = candidates[:page_size]
    next_cursor = typing.cast(int, blocks[-1][0].id) if blocks else cursor
    return blocks, next_cursor, len(candidates) <= page_size

  async def projection_coverage(
    self, filters: BlockQueryFilters | None = None
  ) -> LexicalProjectionCoverage:
    block = col(BlockModel.id)
    record = col(BlockLexicalRecordModel.block)
    version = col(BlockLexicalRecordModel.projected_block_updated_at)
    updated = col(BlockModel.updated_at)
    counts = (
      sqlalchemy.select(
        sqlalchemy.func.count(),
        sqlalchemy.func.count().filter(record.is_(None)),
        sqlalchemy.func.count().filter(
          record.is_not(None), version.is_distinct_from(updated)
        ),
        sqlalchemy.func.count().filter(version == updated, _content_pending()),
      )
      .select_from(BlockModel)
      .outerjoin(BlockLexicalRecordModel, record == block)
      .where(*block_predicates(filters))
    )
    total, missing, stale, pending = (await self._session.execute(counts)).one()
    return LexicalProjectionCoverage(
      total=total, missing_count=missing, stale_count=stale, content_pending_count=pending
    )

  async def current_labels(self, versions: dict[int, datetime.datetime]) -> dict[int, str]:
    """Only return labels for the exact Block versions the caller has seen."""
    record = BlockLexicalRecordModel
    statement = sqlalchemy.select(col(record.block), col(record.label)).where(
      sqlalchemy.tuple_(col(record.block), col(record.projected_block_updated_at)).in_(
        list(versions.items())
      )
    )
    return {identity: label for identity, label in await self._session.execute(statement)}

  async def label_page(
    self, filters: BlockQueryFilters, *, limit: int, after: int | None
  ) -> list[dict]:
    """Keep every matching id, even when its projection is absent or outdated."""
    block = col(BlockModel.id)
    record = BlockLexicalRecordModel
    statement = (
      sqlalchemy.select(block, sqlalchemy.func.left(col(record.label), 256).label("label"))
      .select_from(BlockModel)
      .outerjoin(
        record,
        sqlalchemy.and_(
          col(record.block) == block,
          col(record.projected_block_updated_at) == col(BlockModel.updated_at),
        ),
      )
      .where(*block_predicates(filters))
    )
    return await metadata_page(self._session, statement, block, limit=limit, after=after)

  async def pending_versions(self, limit: int) -> dict[int, datetime.datetime]:
    """Bounded scheduling probe. No content or external reads."""
    statement = (
      self._candidates(None, automatic=True)
      .with_only_columns(col(BlockModel.id), col(BlockModel.updated_at))
      .order_by(col(BlockModel.updated_at).desc())
      .limit(limit)
    )
    return {
      identity: version for identity, version in await self._session.execute(statement)
    }

  async def has_missing_or_stale_projection(self, after_block: int = 0) -> bool:
    candidates = self._candidates(None)
    if after_block:
      candidates = candidates.where(col(BlockModel.id) > after_block)
    return bool(await self._session.scalar(sqlalchemy.select(candidates.exists())))

  @staticmethod
  def _candidates(
    rebuild_cutoff: datetime.datetime | None,
    *,
    automatic: bool = False,
    include_shallow: bool = False,
  ):
    record = BlockLexicalRecordModel
    version = col(record.projected_block_updated_at)
    updated = col(BlockModel.updated_at)
    pending = _content_pending()
    if automatic:
      # The last job may cover another page or have truncated diagnostics.
      # Only defer a failed read of the same version, never a changed pointer.
      pending = sqlalchemy.and_(
        pending,
        col(record.content_pending_at)
        <= sqlalchemy.func.statement_timestamp() - datetime.timedelta(hours=6),
      )
    needs_projection = sqlalchemy.or_(
      col(record.block).is_(None), version.is_distinct_from(updated), pending
    )
    if automatic and (paused := current_core().options.paused_index_storage_ids):
      storage = col(BlockModel.storage)
      needs_projection = sqlalchemy.and_(
        needs_projection, sqlalchemy.or_(storage.is_(None), storage.not_in(paused))
      )
    shallow = sqlalchemy.false()
    if rebuild_cutoff is not None:
      needs_projection = sqlalchemy.and_(
        col(BlockModel.created_at) <= rebuild_cutoff,
        sqlalchemy.or_(needs_projection, col(record.updated_at) < rebuild_cutoff),
      )
    elif include_shallow:
      # Older writers update updated_at without knowing about the marker.
      shallow = sqlalchemy.and_(
        col(record.shallow_projection_at) == col(record.updated_at), version == updated
      )
      needs_projection = sqlalchemy.or_(needs_projection, shallow)
    return (
      sqlmodel.select(BlockModel, shallow)
      .outerjoin(record, col(record.block) == col(BlockModel.id))
      .where(needs_projection)
    )

  async def claim_materialization(
    self, block_id: int, version: datetime.datetime
  ) -> BlockModel | None:
    """Consume one shallow projection before the external call, even on empty output."""
    block = await self._session.get(BlockModel, block_id, with_for_update=True)
    if block is None or block.updated_at != version:
      return None
    record = BlockLexicalRecordModel
    claimed = await self._session.scalar(
      sqlalchemy.update(record)
      .where(
        col(record.block) == block_id,
        col(record.projected_block_updated_at) == version,
        col(record.shallow_projection_at) == col(record.updated_at),
      )
      .values(shallow_projection_at=None)
      .returning(col(record.block))
    )
    return block if claimed is not None else None

  async def upsert(
    self,
    projections: list[LexicalProjection],
    *,
    replace_current: bool,
    rebuild_cutoff: datetime.datetime | None,
    content_pending: bool = False,
    include_vector: bool = True,
  ) -> int:
    block_id = col(BlockModel.id)
    updated_at = col(BlockModel.updated_at)
    version_rows = await self._session.execute(
      sqlmodel.select(block_id, updated_at)
      .where(block_id.in_([p.block for p in projections]))
      .order_by(block_id)
      .with_for_update()
    )
    versions = {key: version for key, version in version_rows}
    now = sqlalchemy.func.current_timestamp()
    rows = []
    for projection in projections:
      if versions.get(projection.block) != projection.block_updated_at:
        continue
      # PostgreSQL text cannot contain NUL. Keep the word boundary and offsets
      # in both the literal projection and the full-text vector.
      label = projection.label.replace("\x00", " ")
      text = projection.text.replace("\x00", " ") if projection.text is not None else None
      label_vector = sqlalchemy.func.setweight(
        sqlalchemy.func.to_tsvector("simple", label),
        sqlalchemy.literal_column("'A'::\"char\""),
      )
      text_vector = sqlalchemy.func.setweight(
        sqlalchemy.func.to_tsvector("simple", text or ""),
        sqlalchemy.literal_column("'D'::\"char\""),
      )
      rows.append(
        {
          "block": projection.block,
          "projected_block_updated_at": projection.block_updated_at,
          "label": label,
          "text": text,
          "shallow_projection_at": now if projection.shallow else None,
          "content_pending_at": now if content_pending else None,
          "search_vector": label_vector.op("||")(text_vector)
          if include_vector
          else sqlalchemy.func.to_tsvector("simple", ""),
        }
      )
    if not rows:
      return 0
    if content_pending:
      # Renew only the retry clock. Rewriting the label/text would invalidate
      # downstream segments, and a concurrent successful read must always win.
      record = BlockLexicalRecordModel
      await self._session.execute(
        sqlalchemy.update(record)
        .where(
          col(record.block).in_([row["block"] for row in rows]),
          col(record.projected_block_updated_at) == col(BlockModel.updated_at),
          col(record.block) == col(BlockModel.id),
          _content_pending(),
        )
        .values(content_pending_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
      )
    statement = insert(BlockLexicalRecordModel).values(rows)
    recorded_version = col(BlockLexicalRecordModel.projected_block_updated_at)
    can_replace = recorded_version.is_distinct_from(
      statement.excluded.projected_block_updated_at
    )
    # Never replace a successful result with a failed read of the same
    # version, even during a rebuild or when another Peer wins the race.
    if not content_pending:
      can_replace = sqlalchemy.or_(can_replace, _content_pending())
    if replace_current and not content_pending:
      can_replace = sqlalchemy.or_(
        can_replace, statement.excluded.shallow_projection_at.is_(None)
      )
    if rebuild_cutoff is not None and not content_pending:
      can_replace = sqlalchemy.or_(
        can_replace, col(BlockLexicalRecordModel.updated_at) < rebuild_cutoff
      )
    write = statement.on_conflict_do_update(
      index_elements=["block"],
      set_={
        "label": statement.excluded.label,
        "text": statement.excluded.text,
        "search_vector": statement.excluded.search_vector,
        "projected_block_updated_at": statement.excluded.projected_block_updated_at,
        "updated_at": now,
        "shallow_projection_at": statement.excluded.shallow_projection_at,
        "content_pending_at": statement.excluded.content_pending_at,
      },
      where=can_replace,
    )
    written = await self._session.scalars(
      write.returning(col(BlockLexicalRecordModel.block))
    )
    return len(written.all())

  @classmethod
  def _word_substrings(cls, normalized: str):
    """Match all literal words, including parts of unspaced Chinese lexemes."""
    # Keep one indexed substring probe. Bind the rest as one array so a
    # pasted query cannot expand into an unbounded SQL expression.
    words = list(dict.fromkeys(normalized.split()))
    longest = max(words, key=len)
    words.remove(longest)
    anchor = f"%{cls._escape_like(longest)}%"
    patterns = sqlalchemy.literal(
      [f"%{cls._escape_like(word)}%" for word in words], type_=ARRAY(sqlalchemy.Text)
    )
    label, body = col(BlockLexicalRecordModel.label), col(BlockLexicalRecordModel.text)
    anywhere = sqlalchemy.func.concat_ws("\n", label, body)
    return sqlalchemy.and_(
      sqlalchemy.or_(label.ilike(anchor), body.ilike(anchor)),
      anywhere.ilike(sqlalchemy.all_(patterns)),
    )

  @staticmethod
  def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
