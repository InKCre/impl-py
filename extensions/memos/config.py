"""Configuration owned by the Memos extension."""

import pydantic
import sqlmodel

from inkcre_core.schemas.info_base.storage import StorageID


class MemosConfig(sqlmodel.SQLModel):
  """Deployment-scoped Memos backend configuration."""

  model_config = pydantic.ConfigDict(extra="forbid")

  personal_access_token: str | None = pydantic.Field(
    default=None,
    pattern=r"^memos_pat_[0-9A-Za-z]{32}$",
  )
  attachment_storage_id: StorageID | None = pydantic.Field(
    default=None,
    strict=True,
    ge=-(2**31),
    lt=2**31,
    title="Attachment Storage ID",
    description="Writable Storage or pool for new uploads. Leave empty to use PostgreSQL.",
  )
