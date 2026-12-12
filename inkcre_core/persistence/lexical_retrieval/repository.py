import datetime
import typing

import sqlalchemy
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
import sqlmodel

from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.persistence.info_base.filters import block_predicates
from inkcre_core.schemas.lexical_retrieval import (
  BlockLexicalRecordModel,
  LexicalProjectionCoverage,
)


class LexicalRepository:
  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  async def search(
    self, normalized: str, limit: int, filters: BlockQueryFilters | None = None
  ):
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
      sqlmodel.select(BlockModel, BlockLexicalRecordModel, evidence, rank)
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
      .order_by(
        sqlalchemy.desc(evidence_class),
        sqlalchemy.desc(term_rank),
        block_columns.id,
      )
      .limit(limit)
    )
    return (await self._session.execute(statement)).all()

  async def candidate_page(
    self,
    cursor: int,
    page_size: int,
    rebuild_cutoff: datetime.datetime | None,
    *,
    include_shallow: bool,
  ) -> tuple[list[tuple[BlockModel, bool]], int, bool]:
    key = sqlmodel.col(BlockModel.id)
    statement = self._candidates(rebuild_cutoff, include_shallow).where(key > cursor)
    result = await self._session.execute(statement.order_by(key).limit(page_size + 1))
    candidates = [(block, bool(shallow)) for block, shallow in result]
    blocks = candidates[:page_size]
    next_cursor = typing.cast(int, blocks[-1][0].id) if blocks else cursor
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

  async def has_missing_or_stale_projection(self, after_block: int = 0) -> bool:
    candidates = self._candidates(None)
    if after_block:
      candidates = candidates.where(sqlmodel.col(BlockModel.id) > after_block)
    return bool(await self._session.scalar(sqlalchemy.select(candidates.exists())))

  @staticmethod
  def _candidates(rebuild_cutoff: datetime.datetime | None, include_shallow: bool = False):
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
    shallow = sqlalchemy.false()
    if include_shallow and rebuild_cutoff is None:
      # Older writers update updated_at without knowing about the marker.
      shallow = sqlalchemy.and_(
        record_columns.shallow_projection_at == record_columns.updated_at,
        record_columns.projected_block_updated_at == block_columns.updated_at,
      )
      needs_projection = sqlalchemy.or_(needs_projection, shallow)
    statement = (
      sqlmodel.select(BlockModel, shallow)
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
        sqlmodel.col(record.block) == block_id,
        sqlmodel.col(record.projected_block_updated_at) == version,
        sqlmodel.col(record.shallow_projection_at) == sqlmodel.col(record.updated_at),
      )
      .values(shallow_projection_at=None)
      .returning(sqlmodel.col(record.block))
    )
    return block if claimed is not None else None

  async def upsert(
    self,
    projections: list[dict[str, typing.Any]],
    *,
    replace_current: bool,
    rebuild_cutoff: datetime.datetime | None,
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
      values = projection.copy()
      shallow = values.pop("shallow")
      rows.append(
        {
          **values,
          "shallow_projection_at": sqlalchemy.func.current_timestamp() if shallow else None,
          "search_vector": label_vector.op("||")(text_vector),
        }
      )
    if not rows:
      return 0
    statement = insert(BlockLexicalRecordModel).values(rows)
    recorded_version = sqlmodel.col(BlockLexicalRecordModel.projected_block_updated_at)
    can_replace = recorded_version.is_distinct_from(
      statement.excluded.projected_block_updated_at
    )
    if replace_current:
      can_replace = sqlalchemy.or_(
        can_replace, statement.excluded.shallow_projection_at.is_(None)
      )
    if rebuild_cutoff is not None:
      can_replace = sqlalchemy.or_(
        can_replace, sqlmodel.col(BlockLexicalRecordModel.updated_at) < rebuild_cutoff
      )
    write = statement.on_conflict_do_update(
      index_elements=["block"],
      set_={
        "label": statement.excluded.label,
        "text": statement.excluded.text,
        "search_vector": statement.excluded.search_vector,
        "projected_block_updated_at": statement.excluded.projected_block_updated_at,
        "updated_at": sqlalchemy.func.current_timestamp(),
        "shallow_projection_at": statement.excluded.shallow_projection_at,
      },
      where=can_replace,
    )
    written = await self._session.scalars(
      write.returning(sqlmodel.col(BlockLexicalRecordModel.block))
    )
    return len(written.all())

  @staticmethod
  def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
