import datetime
import typing

import sqlalchemy
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel

from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.lexical_retrieval import (
  BlockLexicalRecordModel,
  LexicalProjectionCoverage,
)


class LexicalRepository:
  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  def _matching(self, normalized: str, filters: BlockQueryFilters | None):
    literal_pattern = f"%{self._escape_like(normalized)}%"

    block_columns = typing.cast(
      typing.Any,
      BlockModel.__table__.c,  # pyrefly: ignore[missing-attribute]
    )
    record_columns = typing.cast(
      typing.Any,
      BlockLexicalRecordModel.__table__.c,  # pyrefly: ignore[missing-attribute]
    )
    query_terms = sqlalchemy.func.plainto_tsquery("simple", normalized)
    label_exact = sqlalchemy.func.lower(record_columns.label) == normalized.lower()
    label_substring = record_columns.label.ilike(literal_pattern, escape="\\")
    text_substring = record_columns.text.ilike(literal_pattern, escape="\\")
    term_match = record_columns.search_vector.op("@@")(query_terms)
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
    term_rank = sqlalchemy.func.ts_rank_cd(record_columns.search_vector, query_terms)
    rank = (evidence_class + term_rank).label("rank")

    statement = (
      sqlalchemy.select(
        BlockModel, record_columns.label, record_columns.text, evidence, rank
      )
      .join(
        BlockLexicalRecordModel,
        record_columns.block == block_columns.id,
      )
      .where(
        *block_predicates(filters),
        sqlalchemy.func.coalesce(
          record_columns.projected_block_updated_at == block_columns.updated_at,
          record_columns.updated_at >= block_columns.updated_at,
        ),
        sqlalchemy.or_(
          label_exact,
          label_substring,
          text_substring,
          term_match,
        ),
      )
    )
    order = (sqlalchemy.desc(evidence_class), sqlalchemy.desc(term_rank), block_columns.id)
    return statement, evidence, rank, order

  async def search(
    self, normalized: str, limit: int, filters: BlockQueryFilters | None = None
  ):
    statement, _, _, order = self._matching(normalized, filters)
    return (await self._session.execute(statement.order_by(*order).limit(limit))).all()

  async def targets(
    self,
    normalized: str,
    limit: int,
    rules: dict[str, dict[str, tuple[dict[str, str], int]]],
    *,
    compact: bool,
  ):
    """Rank lightweight ids before hydration. A shared part keeps its own identity."""
    statement, evidence, rank, order = self._matching(normalized, None)
    hit = statement.with_only_columns(
      sqlmodel.col(BlockModel.id).label("id"),
      sqlmodel.col(BlockModel.resolver).label("kind"),
      evidence,
      rank,
      sqlalchemy.func.row_number().over(order_by=order).label("pos"),
    ).cte("hit")
    owner = aliased(BlockModel, name="owner")
    edge = sqlmodel.col(RelationModel.content)
    fields = sqlalchemy.case(
      (sqlalchemy.func.pg_input_is_valid(edge, "jsonb"), sqlalchemy.cast(edge, JSONB))
    )
    # The common relation points from a readable representation to the original.
    preferences = [(edge == "core.representation.original", 1)]
    for resolver, parts in rules.items():
      for part, (pattern, preference) in parts.items():
        preferences.append(
          (
            sqlalchemy.and_(
              sqlmodel.col(owner.resolver) == resolver,
              hit.c.kind == part,
              fields.op("@>")(sqlalchemy.literal(pattern, type_=JSONB)),
            ),
            preference,
          )
        )
    claims = (
      sqlalchemy.select(
        hit.c.id,
        sqlmodel.col(owner.id).label("target"),
        sqlalchemy.case(*preferences).label("priority"),
      )
      .select_from(hit)
      .join(RelationModel, sqlmodel.col(RelationModel.to_) == hit.c.id)
      .join(owner, sqlmodel.col(owner.id) == sqlmodel.col(RelationModel.from_))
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
    items = (
      sqlalchemy.select(
        hit,
        sqlalchemy.func.coalesce(unique.c.target, hit.c.id).label("target"),
        sqlalchemy.func.coalesce(unique.c.priority, 0).label("priority"),
      )
      .outerjoin(unique, hit.c.id == unique.c.id)
      .cte("items")
    )
    best = sqlalchemy.func.min(items.c.pos).label("best")
    selected = (
      sqlalchemy.select(items.c.target, best)
      .group_by(items.c.target)
      .order_by(best)
      .limit(limit)
      .subquery()
    )
    label = aliased(BlockLexicalRecordModel)
    query = (
      sqlalchemy.select(
        owner,
        sqlmodel.col(label.label).label("owner_label"),
        sqlmodel.col(BlockLexicalRecordModel.label),
        sqlmodel.col(BlockLexicalRecordModel.text),
        items.c.evidence,
        items.c.rank,
      )
      .select_from(selected)
      .join(items, items.c.target == selected.c.target)
      .join(owner, sqlmodel.col(owner.id) == selected.c.target)
      .outerjoin(
        label,
        sqlalchemy.and_(
          sqlmodel.col(label.block) == selected.c.target,
          sqlmodel.col(label.projected_block_updated_at) == sqlmodel.col(owner.updated_at),
        ),
      )
      .join(
        BlockLexicalRecordModel, sqlmodel.col(BlockLexicalRecordModel.block) == items.c.id
      )
      .order_by(selected.c.best, items.c.priority, items.c.pos)
    )
    # The hit already carries the version-checked identity. Only full evidence
    # needs a second join to the blocks table for the matching body.
    if compact:
      query = query.add_columns(items.c.id, items.c.kind)
    else:
      query = query.add_columns(BlockModel).join(
        BlockModel, sqlmodel.col(BlockModel.id) == items.c.id
      )
    return (await self._session.execute(query)).all()

  async def candidate_page(
    self,
    cursor: int,
    page_size: int,
    rebuild_cutoff: datetime.datetime | None,
  ) -> tuple[tuple[BlockModel, ...], int, bool]:
    key = sqlmodel.col(BlockModel.id)
    statement = self._candidates(rebuild_cutoff).where(key > cursor)
    candidates = tuple(
      await self._session.scalars(statement.order_by(key).limit(page_size + 1))
    )
    blocks = candidates[:page_size]
    next_cursor = typing.cast(int, blocks[-1].id) if blocks else cursor
    return blocks, next_cursor, len(candidates) <= page_size

  async def projection_coverage(
    self, filters: BlockQueryFilters | None = None
  ) -> LexicalProjectionCoverage:
    block = sqlmodel.col(BlockModel.id)
    record = sqlmodel.col(BlockLexicalRecordModel.block)
    version = sqlmodel.col(BlockLexicalRecordModel.projected_block_updated_at)
    updated = sqlmodel.col(BlockModel.updated_at)
    candidates = (
      sqlmodel.select(block)
      .outerjoin(BlockLexicalRecordModel, record == block)
      .where(*block_predicates(filters))
    )
    row = (
      await self._session.execute(
        sqlalchemy.select(
          candidates.where(record.is_(None)).exists(),
          candidates.where(record.is_not(None), version.is_distinct_from(updated)).exists(),
        )
      )
    ).one()
    return LexicalProjectionCoverage(missing=row[0], stale=row[1])

  async def has_missing_or_stale_projection(self) -> bool:
    return bool(
      await self._session.scalar(sqlalchemy.select(self._candidates(None).exists()))
    )

  @staticmethod
  def _candidates(rebuild_cutoff: datetime.datetime | None):
    block_columns = typing.cast(
      typing.Any,
      BlockModel.__table__.c,  # pyrefly: ignore[missing-attribute]
    )
    record_columns = typing.cast(
      typing.Any,
      BlockLexicalRecordModel.__table__.c,  # pyrefly: ignore[missing-attribute]
    )
    needs_projection = sqlalchemy.or_(
      record_columns.block.is_(None),
      record_columns.projected_block_updated_at.is_distinct_from(block_columns.updated_at),
    )
    if rebuild_cutoff is not None:
      needs_projection = sqlalchemy.or_(
        needs_projection,
        record_columns.updated_at < rebuild_cutoff,
      )
    statement = (
      sqlmodel.select(BlockModel)
      .outerjoin(
        BlockLexicalRecordModel,
        record_columns.block == block_columns.id,
      )
      .where(needs_projection)
    )
    if rebuild_cutoff is not None:
      statement = statement.where(block_columns.created_at <= rebuild_cutoff)
    return statement

  async def database_now(self) -> datetime.datetime:
    return (
      await self._session.execute(sqlmodel.select(sqlalchemy.func.current_timestamp()))
    ).scalar_one()

  async def upsert(
    self, projections: list[dict[str, typing.Any]], *, replace_current: bool
  ) -> int:
    block_id = sqlmodel.col(BlockModel.id)
    updated_at = sqlmodel.col(BlockModel.updated_at)
    version_rows = await self._session.execute(
      sqlmodel.select(block_id, updated_at)
      .where(block_id.in_([projection["block"] for projection in projections]))
      .order_by(block_id)
      .with_for_update()
    )
    versions = {row["id"]: row["updated_at"] for row in version_rows.mappings()}
    rows = []
    for projection in projections:
      if versions.get(projection["block"]) != projection["projected_block_updated_at"]:
        continue
      label_vector = sqlalchemy.func.setweight(
        sqlalchemy.func.to_tsvector("simple", projection["label"]),
        sqlalchemy.literal_column("'A'::\"char\""),
      )
      text_vector = sqlalchemy.func.setweight(
        sqlalchemy.func.to_tsvector("simple", projection["text"] or ""),
        sqlalchemy.literal_column("'D'::\"char\""),
      )
      rows.append({**projection, "search_vector": label_vector.op("||")(text_vector)})
    if not rows:
      return 0
    statement = insert(BlockLexicalRecordModel).values(rows)
    recorded_version = sqlmodel.col(BlockLexicalRecordModel.projected_block_updated_at)
    write = statement.on_conflict_do_update(
      index_elements=["block"],
      set_={
        "label": statement.excluded.label,
        "text": statement.excluded.text,
        "search_vector": statement.excluded.search_vector,
        "projected_block_updated_at": statement.excluded.projected_block_updated_at,
        "updated_at": sqlalchemy.func.current_timestamp(),
      },
      where=(
        None
        if replace_current
        else recorded_version.is_distinct_from(
          statement.excluded.projected_block_updated_at
        )
      ),
    )
    written = await self._session.scalars(
      write.returning(sqlmodel.col(BlockLexicalRecordModel.block))
    )
    return len(written.all())

  @staticmethod
  def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
