"""Media evidence and source attribution. All vectors stay in one profile."""

from collections.abc import Sequence
from dataclasses import asdict

import sqlalchemy as sa
from sqlalchemy import text
from sqlmodel import col, select

from inkcre_core.persistence.uow import unit_of_work
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.info_base.read_failure import is_read_failure
from inkcre_core.schemas.media_retrieval import (
  Feature,
  MediaCoverage,
  MediaSampleStatus,
  MediaTargetStatus,
)

from inkcre_core.schemas.retrieval import FeatureName
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.persistence.info_base.filters import block_predicates

from .segments import SegmentRepository, Target


class MediaRepository(SegmentRepository):
  async def profiles(self, profile: int | None) -> list[EmbeddingProfileModel]:
    statement = select(EmbeddingProfileModel).where(col(EmbeddingProfileModel.media))
    if profile is not None:
      statement = statement.where(col(EmbeddingProfileModel.id) == profile)
    return list((await self._session.scalars(statement.limit(2))).all())

  async def discover(self, kinds: dict[str, str]) -> None:
    if not kinds:
      return
    await self._session.execute(
      text("""
      INSERT INTO inkcre_internal.semantic_index_targets(profile,block,incremental)
      SELECT p.id,b.id,false FROM inkcre.embedding_profiles p
      JOIN inkcre.blocks b ON b.resolver=ANY(:resolvers)
      WHERE p.media AND NOT EXISTS (
        SELECT FROM inkcre_internal.semantic_index_targets t
        WHERE t.profile=p.id AND t.block=b.id
      ) AND NOT (b.resolver=ANY(:remote) AND EXISTS (
        SELECT FROM inkcre.relations r JOIN inkcre.blocks c ON c.id=r.to_
        WHERE r.from_=b.id AND r.content='content' AND c.resolver=ANY(:original)
      ))
      ORDER BY p.id,b.id
      ON CONFLICT DO NOTHING
    """),
      {
        "resolvers": list(kinds),
        "remote": [k for k, v in kinds.items() if v == "remote"],
        "original": [k for k, v in kinds.items() if v in ("image", "video", "audio")],
      },
    )

  async def original(self, block: int, resolvers: list[str]) -> int:
    rows = await self._session.execute(
      text("""
      SELECT r.part FROM inkcre_internal.feature_bindings r
      JOIN inkcre.blocks b ON b.id=r.part
      WHERE r.owner=:block AND r.role='content' AND b.resolver=ANY(:resolvers)
      ORDER BY r.relation LIMIT 1
    """),
      {"block": block, "resolvers": resolvers},
    )
    return rows.scalar_one_or_none() or block

  async def reset(self, profile: int, resolvers: list[str]) -> None:
    await self._session.execute(
      text("""
      DELETE FROM inkcre_internal.semantic_index_targets t USING inkcre.embedding_profiles p
      WHERE t.profile=p.id AND p.media AND p.id=:profile
        AND EXISTS (
          SELECT FROM inkcre.blocks b WHERE b.id=t.block AND b.resolver=ANY(:resolvers)
        )
    """),
      {"profile": profile, "resolvers": resolvers},
    )

  async def reuse(
    self, profile: int, digests: list[bytes]
  ) -> dict[bytes, tuple[str, tuple[float, ...] | None]]:
    rows = await self._session.execute(
      text("""
      SELECT DISTINCT ON (digest) digest,state,embedding::text
      FROM inkcre_internal.media_features f
      JOIN inkcre_internal.semantic_index_targets t ON f.target=t.id
      WHERE t.profile=:profile AND digest=ANY(CAST(:digests AS bytea[]))
        AND (embedding IS NOT NULL OR state='rejected')
      ORDER BY digest,embedding IS NOT NULL DESC
    """),
      {"profile": profile, "digests": digests},
    )
    return {bytes(d): (state, _vector(v)) for d, state, v in rows}

  async def save(
    self, target: Target, features: Sequence[Feature], reason: str | None, retry: int | None
  ) -> bool:
    if not await self.finish(target, [], reason, retry):
      return False
    if not features and is_read_failure(reason):
      # A failed reread must not lose previous paid or explicitly rejected samples.
      return True
    await self._session.execute(
      text("DELETE FROM inkcre_internal.media_features WHERE target=:id"), {"id": target.id}
    )
    if features:
      await self._session.execute(
        text("""
        INSERT INTO inkcre_internal.media_features(
          target,kind,at_ms,digest,dhash,shape,sound,embedding,state)
        VALUES (:target,:kind,:at_ms,:digest,CAST(:dhash AS bit(64)),CAST(:shape AS vector),
                CAST(:sound AS vector),CAST(:embedding AS vector),:state)
      """),
        [
          {
            **asdict(f),
            "target": target.id,
            "shape": _literal(f.shape),
            "sound": _literal(f.sound),
            "embedding": _literal(f.embedding),
          }
          for f in features
        ],
      )
    return True

  async def coverage(self, profile: int, block: int | None = None) -> MediaCoverage:
    rows = await self._session.execute(
      text("""
      WITH targets AS (
        SELECT id, coalesce(reason, CASE WHEN indexed_at IS NOT NULL THEN 'ready'
                   WHEN attempt IS NOT NULL THEN 'processing' ELSE 'pending' END) AS state
        FROM inkcre_internal.semantic_index_targets WHERE profile=:profile
          AND (CAST(:block AS integer) IS NULL OR block=:block)
      ), samples AS (
        SELECT f.kind,f.digest,f.state FROM inkcre_internal.media_features f
        JOIN targets t ON t.id=f.target
      )
      SELECT 'target',state,count(*) FROM targets GROUP BY state
      UNION ALL SELECT 'sample',state,count(*) FROM samples GROUP BY state
      UNION ALL SELECT 'duplicate','',count(*)-count(DISTINCT digest) FROM samples
        WHERE kind IN ('image','cover','audio','video')
    """),
      {"profile": profile, "block": block},
    )
    result = MediaCoverage(
      profile=profile, block=block, targets={}, samples={}, duplicates=0
    )
    for category, state, count in rows:
      if category == "duplicate":
        result.duplicates = count
      else:
        (result.targets if category == "target" else result.samples)[state] = count
    if block is not None:
      if not result.targets:
        result.targets["not_indexed"] = 1
      else:
        positions = await self._session.execute(
          text("""
          SELECT f.kind,f.state,f.at_ms FROM inkcre_internal.media_features f
          JOIN inkcre_internal.semantic_index_targets t ON t.id=f.target
          WHERE t.profile=:profile AND t.block=:block
          ORDER BY f.at_ms,f.kind
        """),
          {"profile": profile, "block": block},
        )
        result.positions = [
          MediaSampleStatus(
            kind=kind, state=state, at_ms=at if kind in ("frame", "sound") else None
          )
          for kind, state, at in positions
        ]
    return result

  async def targets_by_reason(
    self, profile: int, reason: str, after_block: int | None, limit: int
  ) -> tuple[list[MediaTargetStatus], int | None]:
    # An active claim uses due_at as its lease deadline, not the next retry.
    rows = await self._session.execute(
      text("""
      SELECT block, CASE WHEN attempt IS NULL THEN due_at END AS retry_at,
        attempt IS NOT NULL AS processing
      FROM inkcre_internal.semantic_index_targets
      WHERE profile=:profile AND reason=:reason AND block > :after_block
      ORDER BY block LIMIT :lookahead
    """),
      {
        "profile": profile,
        "reason": reason,
        "after_block": after_block or 0,
        "lookahead": limit + 1,
      },
    )
    page = [MediaTargetStatus.model_validate(row) for row in rows.mappings()]
    return page[:limit], page[limit - 1].block if len(page) > limit else None

  async def reference(self, profile: int, block: int, at_ms: int) -> list[Feature]:
    rows = await self._session.execute(
      text("""
      SELECT DISTINCT ON (kind) kind,at_ms,digest,dhash::text,shape::text,
        sound::text,embedding::text,state
      FROM inkcre_internal.media_features f
      JOIN inkcre_internal.semantic_index_targets t ON t.id=f.target
      WHERE t.profile=:profile AND t.block=:block
      ORDER BY kind,abs(at_ms-:at_ms),at_ms
    """),
      {"profile": profile, "block": block, "at_ms": at_ms},
    )
    return [
      Feature(
        kind, at, bytes(d), h, _vector(shape), _vector(sound), _vector(embedding), state
      )
      for kind, at, d, h, shape, sound, embedding, state in rows
    ]

  @staticmethod
  def candidates(
    request: FeatureQuery,
    profile: int,
    exclude: int | None,
    signals: dict[FeatureName, object],
    min_score: float | None = None,
  ):
    """One score per file and feature, plus a bounded, counted sample preview."""
    # Apply the same block scope before grouping copies and scoring evidence.
    targets = (
      sa.text("""
      SELECT id,block FROM inkcre_internal.semantic_index_targets
      WHERE profile=:profile AND block IS DISTINCT FROM CAST(:exclude AS integer)
    """)
      .bindparams(profile=profile, exclude=exclude)
      .columns(id=sa.Uuid, block=sa.Integer)
      .subquery()
    )
    eligible = (
      sa.select(targets)
      .join(BlockModel, col(BlockModel.id) == targets.c.block)
      .where(*block_predicates(request.filters))
      .cte("media_targets")
    )
    # Only SQL fragments from this fixed map enter the statement. All signals are bound.
    expressions = {
      "exact": ("1.0", "f.digest=:exact"),
      "duplicate": (
        "1-bit_count(f.dhash # CAST(:duplicate AS bit(64)))/64.0",
        "bit_count(f.dhash # CAST(:duplicate AS bit(64))) <= 10",
      ),
      "shape": ("1-(f.shape <=> CAST(:shape AS vector))", "f.shape IS NOT NULL"),
      "semantic": (
        "1-(f.embedding <=> CAST(:semantic AS vector))",
        "f.embedding IS NOT NULL",
      ),
      "sound": ("1-(f.sound <=> CAST(:sound AS vector))", "f.sound IS NOT NULL"),
    }
    params: dict[str, object] = {"previews": request.matches_limit}
    if min_score is not None:
      expr, predicate = expressions["semantic"]
      expressions["semantic"] = expr, f"{predicate} AND {expr} >= :min_score"
      params["min_score"] = min_score
    branches = []
    for mode, value in signals.items():
      params[mode] = _literal(value) if isinstance(value, tuple) else value
      if mode == "words":
        branches.append("""
          SELECT t.block,'words' AS mode,CASE r.role
                   WHEN 'text' THEN CASE WHEN src.resolver='core.audio.v1' THEN 'transcript'
                      ELSE 'ocr' END
                   ELSE r.role END AS kind,
                 NULL::bigint AS at_ms,1.0 AS similarity,c.id AS text_block,
                 substring(line FROM greatest(1,strpos(lower(line),lower(:words))-100)
                 FOR 320) AS excerpt
          FROM media_targets t JOIN inkcre.blocks src ON src.id=t.block
          JOIN inkcre_internal.feature_bindings r ON r.owner=t.block AND r.role IN
            ('text','ocr','transcript','subtitle','alt')
          JOIN inkcre.blocks c ON c.id=r.part
          JOIN inkcre.block_lexical_records l ON l.block=c.id
            AND l.projected_block_updated_at=c.updated_at
          CROSS JOIN LATERAL regexp_split_to_table(l.text,chr(10)) line
          WHERE strpos(lower(line),lower(:words))>0
        """)
      else:
        score, condition = expressions[mode]
        branches.append(f"""
          SELECT t.block,'{mode}' AS mode,f.kind,f.at_ms,({score})::float8 AS similarity,
                 NULL::integer AS text_block,NULL::text AS excerpt
          FROM media_targets t JOIN inkcre_internal.media_features f ON f.target=t.id
          WHERE {condition}
        """)
    # Repeated occurrences in one file contribute just one vote to the ranking.
    statement = (
      text(f"""
      WITH hits AS ({" UNION ALL ".join(branches)}),
      groups AS (
        SELECT min(t.block) AS first_block,array_agg(t.block ORDER BY t.block) AS copies
        FROM media_targets t LEFT JOIN inkcre_internal.media_features f
          ON f.target=t.id AND f.kind IN ('image','audio','video','cover')
        GROUP BY f.kind,f.digest,CASE WHEN f.digest IS NULL THEN t.block END
      ), occurrences AS (
        SELECT DISTINCT ON (g.first_block,h.mode,h.kind,h.at_ms,h.text_block,h.excerpt)
          g.first_block AS target,h.block AS original,h.mode,h.kind,h.at_ms,h.similarity,
          h.text_block,h.excerpt,g.copies
        FROM groups g CROSS JOIN LATERAL unnest(g.copies) member
        JOIN hits h ON h.block=member
        ORDER BY g.first_block,h.mode,h.kind,h.at_ms,h.text_block,h.excerpt,
          h.similarity DESC,h.block
      ), numbered AS (
        SELECT *,row_number() OVER (PARTITION BY target,mode
          ORDER BY similarity DESC,at_ms,kind,text_block,excerpt,original) AS position,
          count(*) OVER (PARTITION BY target,mode) AS total
        FROM occurrences
      )
      SELECT target, mode, max(similarity) AS best,
        jsonb_agg(to_jsonb(n) ORDER BY position) AS samples
      FROM numbered n WHERE position <= :previews GROUP BY target,mode
    """)
      .bindparams(**params)
      .columns(target=sa.Integer, mode=sa.Text, best=sa.Float, samples=sa.JSON)
    )
    return statement.add_cte(eligible).cte("media_candidates")


def _literal(vector: tuple | None) -> str | None:
  return str(list(vector)) if vector else None


def _vector(value: str | None) -> tuple[float, ...] | None:
  return tuple(map(float, value[1:-1].split(","))) if value else None


media_uow = unit_of_work(MediaRepository)
