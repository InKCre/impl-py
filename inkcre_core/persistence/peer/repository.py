import datetime

import sqlalchemy
from sqlalchemy.orm import load_only
from sqlalchemy.dialects.postgresql import JSONB, insert
import sqlmodel

from inkcre_core.persistence.repository import Repository, publish_by_id, seek_page
from inkcre_core.database_contract import PROTOCOL_SCHEMA
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.peer import PeerModel, PeerRef
from inkcre_core.utils.pagination import keyset_page


PEER_LIST_FIELDS = {
  "id",
  "name",
  "application_version",
  "labels",
  "capabilities",
  "lease_expires_at",
  "created_at",
  "updated_at",
}


def _capabilities_fingerprint() -> sqlalchemy.ColumnElement[bytes]:
  return sqlalchemy.func.sha256(
    sqlalchemy.func.convert_to(
      sqlalchemy.cast(PeerModel.capabilities, sqlalchemy.Text),
      sqlalchemy.literal_column("'UTF8'"),
    ),
    type_=sqlalchemy.LargeBinary,
  )


def _other_live_peers(self_id: PeerRef) -> sqlalchemy.ColumnElement[bool]:
  return sqlalchemy.and_(
    sqlmodel.col(PeerModel.id) != self_id,
    sqlmodel.col(PeerModel.lease_expires_at) > sqlalchemy.func.statement_timestamp(),
  )


class PeerRepository(Repository):
  async def register(
    self,
    peer_id: PeerRef,
    name: str,
    application_version: str,
    schema: dict,
  ) -> PeerModel:
    statement = insert(PeerModel).values(
      id=peer_id,
      name=name,
      application_version=application_version,
      labels=[],
      config={},
      config_schema=schema,
      capabilities=[],
    )
    publish = publish_by_id(statement, "application_version", "config_schema")
    changed = await self._session.scalar(publish.returning(PeerModel))
    # An unchanged conflict stays locked but has no RETURNING row.
    return (
      changed if changed is not None else await self._session.get_one(PeerModel, peer_id)
    )

  async def get(self, peer_id: PeerRef, *, for_update: bool = False) -> PeerModel | None:
    statement = sqlmodel.select(PeerModel).where(PeerModel.id == peer_id)
    return await self._one_or_none(statement, lock=for_update)

  async def require_config(self, peer_id: PeerRef) -> dict[str, JSONValue]:
    statement = sqlmodel.select(PeerModel.config).where(PeerModel.id == peer_id)
    row = (await self._session.execute(statement)).one_or_none()
    if row is None:
      raise RuntimeError("Current Peer must be registered before reading config")
    return row[0]

  async def get_all(self) -> tuple[PeerModel, ...]:
    return tuple((await self._session.scalars(sqlmodel.select(PeerModel))).all())

  async def with_leases(
    self,
    *,
    peer_id: PeerRef | None = None,
    limit: int | None = None,
    cursor: PeerRef | None = None,
  ) -> tuple[list[dict[str, object]], PeerRef | None]:
    statement = sqlmodel.select(
      PeerModel,
      sqlalchemy.func.coalesce(
        PeerModel.lease_expires_at > sqlalchemy.func.statement_timestamp(), False
      ),
    )
    if peer_id is not None:
      statement = statement.where(PeerModel.id == peer_id)
    else:
      statement = statement.options(
        load_only(*(getattr(PeerModel, field) for field in PEER_LIST_FIELDS))
      )
    statement = seek_page(statement, sqlmodel.col(PeerModel.id), cursor, limit)
    rows = list((await self._session.execute(statement)).all())
    rows, next_cursor = keyset_page(rows, limit, lambda item: item[0].id)
    return [
      {
        **row.model_dump(
          mode="json", include=PEER_LIST_FIELDS if peer_id is None else None
        ),
        "lease_active": active,
      }
      for row, active in rows
    ], next_cursor

  async def save(self, peer: PeerModel) -> None:
    await self._save_and_refresh(peer)

  async def lock_publication(
    self, peer_id: PeerRef
  ) -> tuple[dict[str, JSONValue], bytes] | None:
    statement = (
      sqlalchemy.select(sqlmodel.col(PeerModel.config), _capabilities_fingerprint())
      .where(sqlmodel.col(PeerModel.id) == peer_id)
      .with_for_update()
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], row[1]) if row is not None else None

  async def sync_capabilities(
    self, peer_id: PeerRef, capabilities_json: str
  ) -> bytes | None:
    """Compare the full JSONB values on a publication miss."""
    snapshot = sqlalchemy.cast(
      sqlalchemy.bindparam("snapshot", capabilities_json, type_=sqlalchemy.Text), JSONB
    )
    statement = (
      sqlalchemy.update(PeerModel)
      .where(
        sqlmodel.col(PeerModel.id) == peer_id,
        sqlmodel.col(PeerModel.capabilities).is_distinct_from(snapshot),
      )
      .values(capabilities=snapshot)
      .returning(_capabilities_fingerprint())
    )
    return (await self._session.execute(statement)).scalar_one_or_none()

  async def renew_lease(self, peer_id: PeerRef, ttl_seconds: int) -> datetime.datetime:
    statement = sqlalchemy.select(
      getattr(sqlalchemy.func, PROTOCOL_SCHEMA).renew_peer_lease(peer_id, ttl_seconds)
    )
    return (await self._session.execute(statement)).scalar_one()

  async def clear_lease(self, peer_id: PeerRef) -> None:
    await self._session.execute(
      sqlalchemy.update(PeerModel)
      .where(sqlmodel.col(PeerModel.id) == peer_id)
      .values(lease_expires_at=None)
    )

  async def has_other_lease(self, self_id: PeerRef) -> bool:
    statement = sqlalchemy.select(sqlalchemy.exists().where(_other_live_peers(self_id)))
    return bool(await self._session.scalar(statement))

  async def candidates(
    self, self_id: PeerRef, route_to_peer: PeerRef | None
  ) -> tuple[PeerModel, ...]:
    statement = sqlmodel.select(PeerModel).where(_other_live_peers(self_id))
    if route_to_peer is not None:
      statement = statement.where(PeerModel.id == route_to_peer)
    return tuple((await self._session.scalars(statement)).all())
