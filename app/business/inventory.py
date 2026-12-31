"""Fields shared by administration lists and write receipts."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from inkcre_core.persistence.discovery import Directory
from inkcre_core.persistence.uow import statement_unit_of_work
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.sink import SinkModel
from inkcre_core.schemas.source import SourceModel


class ExtensionInfo(BaseModel, from_attributes=True):
  name: str
  nickname: str | None


class ConfigInfo(BaseModel, from_attributes=True):
  key: str
  schema_id: str = Field(serialization_alias="schema")
  created_at: datetime
  updated_at: datetime


class SinkInfo(BaseModel, from_attributes=True):
  id: int
  type: str
  nickname: str | None
  enabled: list[UUID]


class SourceInfo(BaseModel, from_attributes=True):
  id: int
  type: str
  nickname: str | None
  storage: int | None
  block: int | None
  created_at: datetime
  updated_at: datetime


_read = statement_unit_of_work(Directory)


async def extensions(limit: int | None, cursor: str | None):
  async with _read() as rows:
    return await rows.entries(
      ExtensionModel, ExtensionInfo, "name", limit=limit, cursor=cursor
    )


async def configs(limit: int | None, cursor: str | None):
  async with _read() as rows:
    return await rows.entries(
      DeploymentConfigModel, ConfigInfo, "key", limit=limit, cursor=cursor
    )


async def sources(limit: int | None, cursor: int | None):
  async with _read() as rows:
    return await rows.entries(SourceModel, SourceInfo, "id", limit=limit, cursor=cursor)


async def sinks(*, limit: int | None = None, cursor: int | None = None):
  async with _read() as rows:
    return await rows.entries(SinkModel, SinkInfo, "id", limit=limit, cursor=cursor)
