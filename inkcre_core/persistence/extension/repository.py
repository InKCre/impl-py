import typing
import uuid

import sqlalchemy
from sqlalchemy.dialects import postgresql
import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.database_contract import PROTOCOL_SCHEMA
from inkcre_core.schemas.extension import ExtensionInstallation, ExtensionModel
from inkcre_core.schemas.peer import PeerModel


class ExtensionRepository(Repository):
  async def list(self) -> tuple[ExtensionModel, ...]:
    rows = await self._session.scalars(
      sqlmodel.select(ExtensionModel).order_by(ExtensionModel.name)
    )
    return tuple(rows)

  async def peer_extensions(
    self,
    peer_id: uuid.UUID,
    *,
    name: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
  ) -> tuple[
    typing.Sequence[tuple[str, str | None, ExtensionInstallation | None]], str | None
  ]:
    # Keep shared extensions even when this Peer has no installation.
    key = sqlmodel.col(ExtensionModel.name)
    statement = sqlalchemy.select(
      key,
      sqlmodel.col(ExtensionModel.nickname),
      sqlmodel.col(ExtensionModel.installations)[str(peer_id)],
    ).order_by(key)
    if name is not None:
      statement = statement.where(key == name)
    if cursor is not None:
      statement = statement.where(key > cursor)
    if limit is not None:
      statement = statement.limit(limit + 1)
    rows = (await self._session.execute(statement)).tuples().all()
    if limit is None or len(rows) <= limit:
      return rows, None
    return rows[:limit], rows[limit - 1][0]

  async def get(self, name: str, *, lock: bool = False) -> ExtensionModel | None:
    statement = sqlmodel.select(ExtensionModel).where(ExtensionModel.name == name)
    return await self._one_or_none(statement, lock=lock)

  async def get_state(self, name: str) -> dict[str, typing.Any] | None:
    return await self._session.scalar(
      sqlalchemy.select(sqlmodel.col(ExtensionModel.state)).where(
        sqlmodel.col(ExtensionModel.name) == name
      )
    )

  async def install_identity(
    self, name: str, nickname: str, peer_id: uuid.UUID
  ) -> ExtensionInstallation | None:
    """Lock the shared identity and return this Peer's selection in the same statement."""
    statement = (
      postgresql.insert(ExtensionModel)
      .values(name=name, nickname=nickname)
      .on_conflict_do_update(index_elements=["name"], set_={"nickname": nickname})
      .returning(sqlmodel.col(ExtensionModel.installations)[str(peer_id)])
    )
    return (await self._session.scalars(statement)).one()

  async def lock_peer_for_selection(self, peer_id: uuid.UUID) -> None:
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
    self, peer_id: uuid.UUID
  ) -> tuple[tuple[str, ExtensionInstallation], ...]:
    name_column = sqlmodel.col(ExtensionModel.name)
    installations = sqlmodel.col(ExtensionModel.installations)
    key = str(peer_id)
    statement = (
      sqlalchemy.select(name_column, installations[key])
      .where(installations.bool_op("?")(key))
      .order_by(name_column)
    )
    return tuple((await self._session.execute(statement)).tuples())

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
