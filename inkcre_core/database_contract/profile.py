from dataclasses import dataclass
from typing import Any

from . import jobs


JsonObject = dict[str, Any]


@dataclass(frozen=True)
class TypeProfile:
  id: str
  description: str
  config_schema: JsonObject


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


@dataclass(frozen=True)
class StorageProfile:
  id: int
  type: str
  nickname: str
  config: JsonObject


def _object_schema(
  title: str,
  description: str,
  properties: JsonObject,
  *,
  required: tuple[str, ...] = (),
) -> JsonObject:
  schema: JsonObject = {
    "description": description,
    "properties": properties,
    "title": title,
    "type": "object",
  }
  if required:
    schema.update(required=list(required), additionalProperties=False)
  return schema


def _positive_integer(default: int) -> JsonObject:
  return {"default": default, "exclusiveMinimum": 0, "type": "integer"}


def _boolean(default: bool) -> JsonObject:
  return {"default": default, "type": "boolean"}


HTTP_STORAGE_SCHEMA = _object_schema(
  "HTTPStorageConfig",
  "Configuration for HTTP storage.",
  {
    "follow_redirects": _boolean(True),
    "max_response_bytes": _positive_integer(64 * 1024 * 1024),
    "timeout": _positive_integer(30),
  },
)

_NONEMPTY_STRING = {"type": "string", "minLength": 1}
_SECRET_STRING = {**_NONEMPTY_STRING, "format": "password", "writeOnly": True}
_REMOTE_STORAGE_PROPERTIES = {
  "endpoint": {
    **_NONEMPTY_STRING,
    "description": "HTTP(S) collection URL including any object prefix.",
    "format": "uri",
  },
  "timeout": _positive_integer(30),
  "max_bytes": _positive_integer(64 * 1024 * 1024),
}

WEB_DAV_STORAGE_SCHEMA = _object_schema(
  "WebDAVStorageConfig",
  "An existing WebDAV collection and Basic authentication credentials.",
  {
    **_REMOTE_STORAGE_PROPERTIES,
    "username": {**_NONEMPTY_STRING, "pattern": "^[^:]+$"},
    "password": _SECRET_STRING,
  },
  required=("endpoint", "username", "password"),
)
S3_STORAGE_SCHEMA = _object_schema(
  "S3StorageConfig",
  "An S3 bucket or prefix endpoint and SigV4 signing credentials.",
  {
    **_REMOTE_STORAGE_PROPERTIES,
    "region": _NONEMPTY_STRING,
    "access_key_id": _NONEMPTY_STRING,
    "secret_access_key": _SECRET_STRING,
    "session_token": {"anyOf": [_SECRET_STRING, {"type": "null"}], "default": None},
  },
  required=("endpoint", "region", "access_key_id", "secret_access_key"),
)
ALIYUN_OSS_STORAGE_SCHEMA = _object_schema(
  "AliyunOSSStorageConfig",
  "An unversioned Alibaba Cloud OSS bucket, private prefix, and RAM credentials.",
  {
    "bucket": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$"},
    "region": {"type": "string", "pattern": "^[a-z0-9]+(-[a-z0-9]+)+$"},
    "prefix": {
      "type": "string",
      "pattern": "^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$",
      "maxLength": 986,
    },
    "access_key_id": _NONEMPTY_STRING,
    "secret_access_key": _SECRET_STRING,
    "session_token": {"anyOf": [_SECRET_STRING, {"type": "null"}], "default": None},
    "timeout": _positive_integer(30),
    "max_bytes": _positive_integer(64 * 1024 * 1024),
  },
  required=("bucket", "region", "prefix", "access_key_id", "secret_access_key"),
)
SFTP_STORAGE_SCHEMA = _object_schema(
  "SFTPStorageConfig",
  "An existing SFTP directory, trusted OpenSSH host keys, and SSH credentials.",
  {
    "host": _NONEMPTY_STRING,
    "port": {"type": "integer", "minimum": 1, "maximum": 65535, "default": 22},
    "username": _NONEMPTY_STRING,
    "known_hosts": _NONEMPTY_STRING,
    "directory": {**_NONEMPTY_STRING, "pattern": "^/"},
    "password": {"anyOf": [_SECRET_STRING, {"type": "null"}], "default": None},
    "private_key": {"anyOf": [_SECRET_STRING, {"type": "null"}], "default": None},
    "private_key_passphrase": {
      "anyOf": [_SECRET_STRING, {"type": "null"}],
      "default": None,
    },
    "timeout": _positive_integer(30),
    "max_bytes": _positive_integer(64 * 1024 * 1024),
  },
  required=("host", "username", "known_hosts", "directory"),
)
SFTP_STORAGE_SCHEMA["oneOf"] = [
  {"required": [key], "properties": {key: _SECRET_STRING}}
  for key in ("password", "private_key")
]

IPFS_STORAGE_SCHEMA = _object_schema(
  "IPFSStorageConfig",
  "Private Kubo RPC endpoint and optional proxy credential.",
  {
    **_REMOTE_STORAGE_PROPERTIES,
    "endpoint": {
      **_NONEMPTY_STRING,
      "description": "Kubo RPC base URL before /api/v0.",
      "format": "uri",
    },
    "bearer_token": {"anyOf": [_SECRET_STRING, {"type": "null"}], "default": None},
  },
  required=("endpoint",),
)
OPENAI_COMPATIBLE_DIALECT_SCHEMA = {
  "additionalProperties": False,
  "description": "Connection values for one OpenAI-compatible provider instance.",
  "properties": {
    "api_key": {
      "minLength": 1,
      "title": "Api Key",
      "type": "string",
    },
    "base_url": {
      "anyOf": [
        {"minLength": 1, "type": "string"},
        {"type": "null"},
      ],
      "default": None,
      "title": "Base Url",
    },
  },
  "required": ["api_key"],
  "title": "OpenAICompatibleConfig",
  "type": "object",
}

OPENAI_RESPONSES_DIALECT_SCHEMA = _object_schema(
  "OpenAIResponsesConfig",
  "Connection and reasoning options for one OpenAI Responses provider.",
  {
    **OPENAI_COMPATIBLE_DIALECT_SCHEMA["properties"],
    "reasoning_effort": {
      "anyOf": [
        {
          "type": "string",
          "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        },
        {"type": "null"},
      ],
      "default": None,
      "title": "Reasoning Effort",
    },
  },
  required=("api_key",),
)

BUILTIN_AI_DIALECTS = (
  TypeProfile(
    "core.openai-compatible.v1",
    "OpenAI-compatible embedding and chat protocol.",
    OPENAI_COMPATIBLE_DIALECT_SCHEMA,
  ),
  TypeProfile(
    "core.alibaba-model-studio.v1",
    "Alibaba Model Studio OpenAI-compatible multimodal chat protocol.",
    OPENAI_COMPATIBLE_DIALECT_SCHEMA,
  ),
  TypeProfile(
    "core.openai-responses.v1",
    "OpenAI Responses API with function calling and reasoning.",
    OPENAI_RESPONSES_DIALECT_SCHEMA,
  ),
)

WRITE_POOL_STORAGE_TYPE = StorageTypeProfile(
  "writable_pool",
  "Distribute new objects uniformly across configured writable Storage instances.",
  _object_schema(
    "WritableStoragePoolConfig",
    "A pool selects one member for each new object.",
    {
      "storage_ids": {
        "type": "array",
        "minItems": 1,
        "uniqueItems": True,
        "items": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
        "description": "IDs of writable Storage instances accessible to the writer.",
      },
    },
    required=("storage_ids",),
  ),
  True,
)

BUILTIN_STORAGE_TYPES = (
  StorageTypeProfile(
    "http",
    "HTTP storage for bounded retrieval of opaque response bytes.",
    HTTP_STORAGE_SCHEMA,
    False,
  ),
)

BUILTIN_STORAGE_TYPES += (
  StorageTypeProfile(
    "aliyun_oss",
    "Immutable Alibaba Cloud OSS objects in a deployment-owned prefix.",
    ALIYUN_OSS_STORAGE_SCHEMA,
    True,
  ),
  StorageTypeProfile(
    "postgresql_binary",
    "PostgreSQL storage for deployment-owned binary content.",
    _object_schema(
      "PostgreSQLBinaryStorageConfig",
      "Configuration for PostgreSQL binary storage.",
      {},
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


BUILTIN_JOB_TYPES = tuple(
  JobTypeProfile(
    spec.id,
    spec.description,
    spec.parameters_model.model_json_schema(),
    spec.default_timeout_seconds,
  )
  for spec in jobs.BUILTINS
)


BUILTIN_STORAGES = (
  StorageProfile(-1, "http", "HTTP", {}),
  StorageProfile(-4, "postgresql_binary", "PostgreSQL Binary", {}),
)

BUILTIN_AI_DIALECTS_BY_ID = {item.id: item for item in BUILTIN_AI_DIALECTS}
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
