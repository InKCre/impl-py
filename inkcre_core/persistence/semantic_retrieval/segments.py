"""Durable work and content-addressed passages for one embedding space."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text

from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.uow import unit_of_work
from inkcre_core.schemas.info_base.main import Vector


@dataclass(frozen=True)
class Target:
  id: UUID
  attempt: UUID
  block: int | None
  relation: int | None
  resolver: str
  destination: str | None
  label: str | None
  body: str | None
  other_label: str | None
  cached: list[bytes]
  previous_reason: str | None

  @property
  def retry(self) -> bool:
    return self.previous_reason == "failed"


@dataclass(frozen=True)
class Segment:
  fingerprint: bytes
  start: int
  end: int
  vector: Vector | None


# Both discovery and claiming must exclude paused targets *before* LIMIT.
# Text segments consume persisted projections and do not fetch originals.
_STORAGE_ALLOWED = """NOT EXISTS (
  SELECT FROM inkcre.blocks b WHERE b.id = t.block
  AND b.storage = ANY(CAST(:paused AS bigint[]))
)"""


class SegmentRepository(Repository):
  async def pending(
    self, *, paused_media_storages: frozenset[int] = frozenset()
  ) -> list[int]:
    rows = await self._session.execute(
      text(f"""
      SELECT p.id FROM inkcre.embedding_profiles p
      JOIN inkcre.ai_models m ON m.id = p.ai_model AND m.enabled
      JOIN inkcre.ai_providers a ON a.id = m.provider AND a.enabled
      WHERE (p.segmented OR p.media) AND EXISTS (
        SELECT FROM inkcre_internal.semantic_index_targets t
        WHERE t.profile = p.id AND t.due_at <= statement_timestamp()
        AND (NOT p.media OR {_STORAGE_ALLOWED})
      ) AND NOT EXISTS (
        SELECT FROM inkcre_internal.semantic_index_targets t WHERE t.profile = p.id
        AND t.reason IN ('budget', 'rate_limited') AND t.due_at > statement_timestamp()
      ) ORDER BY p.id
    """),
      {"paused": list(paused_media_storages)},
    )
    return list(rows.scalars())

  async def rebuild(self, profile: int) -> None:
    await self._session.execute(
      text("""
      UPDATE inkcre_internal.semantic_index_targets SET attempt = NULL, reason = NULL,
        due_at = statement_timestamp(), incremental = false WHERE profile = :profile
    """),
      {"profile": profile},
    )
    await self._session.execute(
      text("""
      DELETE FROM inkcre_internal.semantic_segments s
      USING inkcre_internal.semantic_index_targets t
      WHERE t.id = s.target AND t.profile = :profile
    """),
      {"profile": profile},
    )

  async def claim(
    self, profile: int, limit: int, *, paused_storages: frozenset[int] = frozenset()
  ) -> list[Target]:
    # Reserve some slots for the initial import even during continuous writes.
    rows = await self._session.execute(
      text(f"""
      WITH fresh AS (
        SELECT id FROM inkcre_internal.semantic_index_targets t
        WHERE profile = :profile AND incremental AND due_at <= statement_timestamp()
          AND {_STORAGE_ALLOWED}
        ORDER BY due_at, id LIMIT :fresh FOR UPDATE SKIP LOCKED
      ), backlog AS (
        SELECT id FROM inkcre_internal.semantic_index_targets t
        WHERE profile = :profile AND NOT incremental AND due_at <= statement_timestamp()
          AND {_STORAGE_ALLOWED}
        ORDER BY due_at, id LIMIT (:n - (SELECT count(*) FROM fresh)) FOR UPDATE SKIP LOCKED
      ), claimed AS (
        UPDATE inkcre_internal.semantic_index_targets t SET
          attempt = gen_random_uuid(), due_at = statement_timestamp() + interval '5 minutes'
        WHERE t.id IN (SELECT id FROM fresh UNION ALL SELECT id FROM backlog)
        RETURNING t.*
      )
      SELECT c.id, c.attempt, c.block, c.relation, b.resolver, d.resolver AS destination,
        l.label, CASE WHEN c.block IS NULL THEN r.content ELSE l.text END AS body,
        e.label AS other_label,
        ARRAY(SELECT fingerprint FROM inkcre_internal.semantic_segments
              WHERE target = c.id) AS cached,
        c.reason
      FROM claimed c
      LEFT JOIN inkcre.relations r ON r.id = c.relation
      JOIN inkcre.blocks b ON b.id = coalesce(c.block, r.from_)
      LEFT JOIN inkcre.blocks d ON d.id = r.to_
      LEFT JOIN inkcre.block_lexical_records l ON l.block = b.id
        AND l.projected_block_updated_at = b.updated_at
      LEFT JOIN inkcre.block_lexical_records e ON e.block = d.id
        AND e.projected_block_updated_at = d.updated_at
      ORDER BY c.incremental DESC, c.changed_at, c.id
    """),
      {
        "profile": profile,
        "n": limit,
        "fresh": max(1, limit - limit // 4),
        "paused": list(paused_storages),
      },
    )
    return [Target(*row) for row in rows]

  async def current(
    self, attempts: Sequence[UUID], model: int, dimensions: int
  ) -> set[UUID]:
    rows = await self._session.execute(
      text("""
      SELECT t.attempt FROM inkcre_internal.semantic_index_targets t
      JOIN inkcre.embedding_profiles p ON p.id=t.profile AND (p.segmented OR p.media)
      JOIN inkcre.ai_models m ON m.id=p.ai_model AND m.enabled
      JOIN inkcre.ai_providers a ON a.id=m.provider AND a.enabled
      WHERE t.attempt = ANY(:attempts) AND m.id=:model AND p.dimensions=:dimensions
    """),
      {"attempts": list(attempts), "model": model, "dimensions": dimensions},
    )
    return set(rows.scalars())

  async def finish(
    self,
    target: Target,
    segments: Sequence[Segment],
    reason: str | None,
    retry_seconds: int | None = None,
  ) -> bool:
    # A writer can invalidate several targets in a different order from this
    # batch. Never wait for it while holding another target. On commit its
    # trigger requeues the changed target. On rollback the existing lease expires.
    changed = await self._session.execute(
      text("""
      UPDATE inkcre_internal.semantic_index_targets SET
        attempt = NULL, reason = :reason,
        indexed_at = CASE WHEN CAST(:reason AS text) IS NULL THEN statement_timestamp()
                          ELSE indexed_at END,
        due_at = statement_timestamp() + CAST(:retry AS integer) * interval '1 second'
      WHERE id = (
        SELECT t.id FROM inkcre_internal.semantic_index_targets t
        WHERE t.id = :id AND t.attempt = :attempt
        FOR NO KEY UPDATE SKIP LOCKED
      ) AND profile IN (
        SELECT p.id FROM inkcre.embedding_profiles p
        JOIN inkcre.ai_models m ON m.id = p.ai_model AND m.enabled
        JOIN inkcre.ai_providers a ON a.id = m.provider AND a.enabled
        WHERE (p.segmented OR p.media)
      )
      RETURNING id
    """),
      {
        "id": target.id,
        "attempt": target.attempt,
        "reason": reason,
        "retry": retry_seconds,
      },
    )
    if changed.scalar_one_or_none() is None:
      return False
    if retry_seconds is None and target.cached:
      await self._session.execute(
        text("""
        DELETE FROM inkcre_internal.semantic_segments
        WHERE target = :id AND NOT (fingerprint = ANY(CAST(:keep AS bytea[])))
      """),
        {"id": target.id, "keep": [s.fingerprint for s in segments]},
      )
    if segments:
      await self._session.execute(
        text("""
        INSERT INTO inkcre_internal.semantic_segments
          (target, fingerprint, start_offset, end_offset, embedding)
        SELECT :id, :hash, :start, :end, coalesce(CAST(:vector AS vector),
          (SELECT embedding FROM inkcre_internal.semantic_segments
           WHERE target = :id AND fingerprint = :hash))
        ON CONFLICT (target, fingerprint) DO UPDATE
          SET start_offset=excluded.start_offset, end_offset=excluded.end_offset
      """),
        [
          {
            "id": target.id,
            "hash": s.fingerprint,
            "start": s.start,
            "end": s.end,
            "vector": str(list(s.vector)) if s.vector is not None else None,
          }
          for s in segments
        ],
      )
    return True


segment_uow = unit_of_work(SegmentRepository)
