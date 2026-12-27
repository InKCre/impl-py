from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter
from sqlmodel import SQLModel

from . import jobs, storage


JsonObject = dict[str, Any]


@dataclass(frozen=True)
class StorageTypeProfile:
  id: str
  description: str
  config_schema: JsonObject
  writable: bool


@dataclass(frozen=True)
class JobTypeProfile:
  id: str
  description: str
  parameters_schema: JsonObject
  default_timeout_seconds: int

  @classmethod
  def from_definition(cls, spec: jobs.JobDefinition) -> "JobTypeProfile":
    return cls(
      spec.id,
      spec.description,
      spec.parameters_model.model_json_schema(),
      spec.default_timeout_seconds,
    )


@dataclass(frozen=True)
class StorageProfile:
  id: int
  type: str
  nickname: str
  config: JsonObject


def _storage_schema(model: type[SQLModel], description: str) -> JsonObject:
  """The catalog supplies its own wording and no generated field titles."""
  document = model.model_json_schema()
  document["description"] = description
  properties = document["properties"]
  for field in properties.values():
    field.pop("title", None)
  if issubclass(model, storage.RemoteStorageConfig):
    properties["endpoint"]["format"] = "uri"
  return document


HTTP_STORAGE_SCHEMA = _storage_schema(
  storage.HTTPStorageConfig, "Configuration for HTTP storage."
)
WEB_DAV_STORAGE_SCHEMA = _storage_schema(
  storage.WebDAVStorageConfig,
  "An existing WebDAV collection and Basic authentication credentials.",
)
S3_STORAGE_SCHEMA = _storage_schema(
  storage.S3StorageConfig, "An S3 bucket or prefix endpoint and SigV4 signing credentials."
)
ALIYUN_OSS_STORAGE_SCHEMA = _storage_schema(
  storage.AliyunOSSStorageConfig,
  "An unversioned Alibaba Cloud OSS bucket, private prefix, and RAM credentials.",
)
IPFS_STORAGE_SCHEMA = _storage_schema(
  storage.IPFSStorageConfig, "Private Kubo RPC endpoint and optional proxy credential."
)
IPFS_STORAGE_SCHEMA["properties"]["endpoint"]["description"] = (
  "Kubo RPC base URL before /api/v0."
)
SFTP_STORAGE_SCHEMA = _storage_schema(
  storage.SFTPStorageConfig,
  "An existing SFTP directory, trusted OpenSSH host keys, and SSH credentials.",
)
# Mirror the driver checks that are not expressible by the field types alone.
SFTP_STORAGE_SCHEMA["properties"]["directory"]["pattern"] = "^/"
SFTP_STORAGE_SCHEMA["oneOf"] = [
  {"required": [key], "properties": {key: TypeAdapter(storage.StorageSecret).json_schema()}}
  for key in ("password", "private_key")
]

WRITE_POOL_STORAGE_TYPE = StorageTypeProfile(
  "writable_pool",
  "Distribute new objects uniformly across configured writable Storage instances.",
  {
    "title": "WritableStoragePoolConfig",
    "description": "A pool selects one member for each new object.",
    "type": "object",
    "properties": {
      "storage_ids": {
        "type": "array",
        "minItems": 1,
        "uniqueItems": True,
        "items": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
        "description": "IDs of writable Storage instances accessible to the writer.",
      },
    },
    "required": ["storage_ids"],
    "additionalProperties": False,
  },
  True,
)

BUILTIN_STORAGE_TYPES = (
  StorageTypeProfile(
    "http",
    "HTTP storage for bounded retrieval of opaque response bytes.",
    HTTP_STORAGE_SCHEMA,
    False,
  ),
  StorageTypeProfile(
    "aliyun_oss",
    "Immutable Alibaba Cloud OSS objects in a deployment-owned prefix.",
    ALIYUN_OSS_STORAGE_SCHEMA,
    True,
  ),
  StorageTypeProfile(
    "postgresql_binary",
    "PostgreSQL storage for deployment-owned binary content.",
    _storage_schema(
      storage.PostgreSQLBinaryStorageConfig, "Configuration for PostgreSQL binary storage."
    ),
    True,
  ),
  StorageTypeProfile(
    "ipfs",
    "Immutable binary content retained by a private IPFS node.",
    IPFS_STORAGE_SCHEMA,
    True,
  ),
  StorageTypeProfile(
    "s3",
    "S3-compatible object storage for deployment-owned binary content.",
    S3_STORAGE_SCHEMA,
    True,
  ),
  StorageTypeProfile(
    "sftp",
    "SFTP directory for deployment-owned binary content.",
    SFTP_STORAGE_SCHEMA,
    True,
  ),
  StorageTypeProfile(
    "webdav",
    "WebDAV collection for deployment-owned binary content.",
    WEB_DAV_STORAGE_SCHEMA,
    True,
  ),
  WRITE_POOL_STORAGE_TYPE,
)


BUILTIN_JOB_TYPES = tuple(JobTypeProfile.from_definition(spec) for spec in jobs.BUILTINS)


BUILTIN_STORAGES = (
  StorageProfile(-1, "http", "HTTP", {}),
  StorageProfile(-4, "postgresql_binary", "PostgreSQL Binary", {}),
)

BUILTIN_STORAGE_TYPES_BY_ID = {item.id: item for item in BUILTIN_STORAGE_TYPES}
BUILTIN_JOB_TYPES_BY_ID = {item.id: item for item in BUILTIN_JOB_TYPES}


# Retain the legacy schema exports, including their catalog object identity.
def _schema(job_type: str) -> JsonObject:
  return BUILTIN_JOB_TYPES_BY_ID[job_type].parameters_schema


SOURCE_COLLECT_PARAMETERS_SCHEMA = _schema(jobs.SOURCE_COLLECT.id)
SOURCE_BACKFILL_PARAMETERS_SCHEMA = _schema(jobs.SOURCE_BACKFILL.id)
LEXICAL_MAINTENANCE_PARAMETERS_SCHEMA = _schema(jobs.LEXICAL_MAINTAIN.id)
SEMANTIC_MAINTENANCE_PARAMETERS_SCHEMA = _schema(jobs.SEMANTIC_MAINTAIN.id)
MEDIA_INTERPRETATION_PARAMETERS_SCHEMA = _schema(jobs.MEDIA_INTERPRETATION.id)
AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA = _schema(jobs.RUMINATION.id)
