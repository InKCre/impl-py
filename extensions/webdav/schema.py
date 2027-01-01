import re
from functools import cached_property

from pydantic import BaseModel, ConfigDict, Field, field_validator

from inkcre_core.business.info_base.storage.dav import canonical_url
from inkcre_core.business.info_base.storage.http import DEFAULT_MAX_RESPONSE_BYTES

REVISION_RESOLVER = "extensions.webdav.revision.v1"
CONTENT_RELATION = "content"


class WebDAVSourceConfig(BaseModel):
  model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

  collection_url: str = Field(description="Directory URL ending in /")
  connection_id: str = Field(
    pattern=r"^[A-Z][A-Z0-9_]{0,63}$",
    description="Deployment connection ID in INKCRE_WEBDAV_CONNECTION_<ID>",
  )
  request_timeout_seconds: int = Field(default=30, gt=0)
  max_listing_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
  max_file_bytes: int = Field(default=DEFAULT_MAX_RESPONSE_BYTES, gt=0)

  @field_validator("collection_url")
  @classmethod
  def _validate_collection(cls, value: str) -> str:
    return str(canonical_url(value, collection=True))

  exclude_paths: list[str] = Field(
    default_factory=list,
    description="Regex match on decoded relative paths. Folders end in /.",
  )

  @field_validator("exclude_paths")
  @classmethod
  def _validate_patterns(cls, values: list[str]) -> list[str]:
    for index, value in enumerate(values):
      try:
        re.compile(value)
      except (re.error, OverflowError) as error:
        raise ValueError(
          f"Invalid exclude_paths regular expression at index {index}"
        ) from error
    return values

  @cached_property
  def patterns(self) -> tuple[re.Pattern[str], ...]:
    return tuple(map(re.compile, self.exclude_paths))

  def excludes(self, path: str) -> bool:
    parts = path.rstrip("/").split("/")
    return any(
      pattern.match(candidate)
      for pattern in self.patterns
      for candidate in (path, *("/".join(parts[:i]) + "/" for i in range(1, len(parts))))
    )


class FileRevision(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True)

  url: str
  path: str
  sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
  etag: str | None = None
  last_modified: str | None = None
