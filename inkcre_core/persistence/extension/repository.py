"""Session-bound access to shared Extension rows and installation patches."""

import typing
import uuid

import sqlalchemy
from sqlalchemy.dialects import postgresql
import sqlmodel
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.database_contract import PROTOCOL_SCHEMA
from inkcre_core.schemas.extension import ExtensionInstallation, ExtensionModel
from inkcre_core.schemas.peer import PeerModel


class ExtensionRepository:
  def __init__(self, session: AsyncSession) -> None:
    self._session = session

  async def list(self):
    rows = await self._session.scalars(
      sqlmodel.select(ExtensionModel).order_by(ExtensionModel.name)
    )
    return tuple(rows)

  async def page(
    self, limit: int, cursor: str | None
  ) -> tuple[typing.Sequence[ExtensionModel], str | None]:
    key = sqlmodel.col(ExtensionModel.name)
    statement = sqlmodel.select(ExtensionModel).order_by(key).limit(limit + 1)
    if cursor is not None:
      statement = statement.where(key > cursor)
    rows = list(await self._session.scalars(statement))
    return rows[:limit], rows[limit - 1].name if len(rows) > limit else None

  async def get(self, name: str, *, lock: bool = False):
    statement = sqlmodel.select(ExtensionModel).where(ExtensionModel.name == name)
    if lock:
      statement = statement.with_for_update()
    return (await self._session.scalars(statement)).one_or_none()

  async def try_install_lock(self, name: str) -> bool:
    result = await self._session.execute(
      sqlalchemy.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
      {"name": name},
    )
    return bool(result.scalar_one())

  async def lock_peer_for_selection(self, peer_id: uuid.UUID) -> None:
    # Peer deletion and new installations lock the Peer before the Extension row.
    await self._session.execute(
      sqlmodel.select(PeerModel.id)
      .where(PeerModel.id == peer_id)
      .with_for_update(read=True, key_share=True)
    )

  async def save(self, row: ExtensionModel) -> None:
    self._session.add(row)
    await self._session.flush()

  async def delete(self, row: ExtensionModel) -> None:
    await self._session.delete(row)

  async def list_participations(
    self, peer_id: uuid.UUID, *, names: tuple[str, ...] | None = None
  ) -> tuple[tuple[str, ExtensionInstallation], ...]:
    name_column = sqlmodel.col(ExtensionModel.name)
    installations = sqlmodel.col(ExtensionModel.installations)
    key = str(peer_id)
    statement = (
      sqlalchemy.select(name_column, installations[key])
      .where(installations.bool_op("?")(key))
      .order_by(name_column)
    )
    if names is not None:
      statement = statement.where(name_column.in_(names))
    rows = await self._session.execute(statement)
    return tuple((name, installation) for name, installation in rows)

  async def get_participation(
    self, name: str, peer_id: uuid.UUID, *, lock: bool = False
  ) -> ExtensionInstallation | None:
    installation = sqlmodel.col(ExtensionModel.installations)[str(peer_id)]
    statement = sqlalchemy.select(installation).where(
      sqlmodel.col(ExtensionModel.name) == name
    )
    if lock:
      statement = statement.with_for_update()
    return (await self._session.scalars(statement)).one_or_none()

  async def patch_participation(
    self,
    name: str,
    peer_id: uuid.UUID,
    patch: dict[str, typing.Any] | None,
    *,
    expected: dict[str, typing.Any] | None,
  ) -> ExtensionInstallation | None:
    jsonb = postgresql.JSONB(none_as_null=True)
    statement = sqlalchemy.text(
      f"SELECT {PROTOCOL_SCHEMA}.patch_extension_installation("
      ":name, :peer_id, :patch, :expected)"
    ).bindparams(
      sqlalchemy.bindparam("peer_id", type_=postgresql.UUID(as_uuid=True)),
      sqlalchemy.bindparam("patch", type_=jsonb),
      sqlalchemy.bindparam("expected", type_=jsonb),
    )
    return await self._session.scalar(
      statement, {"name": name, "peer_id": peer_id, "patch": patch, "expected": expected}
    )
