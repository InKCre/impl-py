"""Persistent provenance for a locally imported Mail archive."""

import pydantic

from app.business.source import SourceBase
from app.schemas.job import JobModel


class MailArchiveConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", str_strip_whitespace=True)

  name: str = pydantic.Field(min_length=1)


class ArchiveSource(SourceBase[MailArchiveConfig], config_cls=MailArchiveConfig):
  """Mail archive populated by the local operator import tool."""

  async def collect(self, job: JobModel, config: pydantic.BaseModel) -> None:
    del job, config
    raise ValueError("Use the local Mail archive import tool to add messages")
