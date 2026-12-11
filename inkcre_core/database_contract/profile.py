"""Checked-in built-in catalog profile.

The profile is data only. Reconciliation can consume it without importing FastAPI,
application settings, extension runtimes, or the scheduler.
"""

from dataclasses import dataclass
from typing import Any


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


SOURCE_COLLECT_PARAMETERS_SCHEMA = {
  "additionalProperties": False,
  "description": "Parameters of the exact ordinary Source Job type.",
  "properties": {
    "config": {
      "additionalProperties": True,
      "title": "Config",
      "type": "object",
    },
    "source": {"title": "Source", "type": "integer"},
  },
  "required": ["source"],
  "title": "SourceCollectParameters",
  "type": "object",
}

SOURCE_BACKFILL_PARAMETERS_SCHEMA = {
  **SOURCE_COLLECT_PARAMETERS_SCHEMA,
  "description": "Parameters of the exact historical Source Job type.",
  "title": "SourceBackfillParameters",
}

LEXICAL_MAINTENANCE_PARAMETERS_SCHEMA = {
  "$defs": {
    "LexicalMaintenanceOptions": {
      "additionalProperties": False,
      "properties": {
        "after_block": {
          "default": 0,
          "minimum": 0,
          "maximum": 2147483647,
          "title": "After Block",
          "type": "integer",
        },
        "diagnostic_limit": {
          "default": 20,
          "minimum": 0,
          "title": "Diagnostic Limit",
          "type": "integer",
        },
        "max_records": {
          "default": 100,
          "minimum": 1,
          "title": "Max Records",
          "type": "integer",
        },
        "rebuild_cutoff": {
          "anyOf": [{"format": "date-time", "type": "string"}, {"type": "null"}],
          "default": None,
          "title": "Rebuild Cutoff",
        },
        "scan_page_size": {
          "default": 100,
          "minimum": 1,
          "title": "Scan Page Size",
          "type": "integer",
        },
      },
      "title": "LexicalMaintenanceOptions",
      "type": "object",
    }
  },
  "additionalProperties": False,
  "properties": {
    "options": {"$ref": "#/$defs/LexicalMaintenanceOptions"},
  },
  "title": "LexicalMaintenanceJobParameters",
  "type": "object",
}

SEMANTIC_MAINTENANCE_PARAMETERS_SCHEMA = {
  "$defs": {
    "EmbeddingMaintenanceOptions": {
      "additionalProperties": False,
      "description": "Peer-local bounds for one resumable maintenance invocation.",
      "properties": {
        "batch_size": {
          "default": 20,
          "minimum": 1,
          "title": "Batch Size",
          "type": "integer",
        },
        "diagnostic_limit": {
          "default": 20,
          "minimum": 0,
          "title": "Diagnostic Limit",
          "type": "integer",
        },
        "max_embeddings": {
          "default": 100,
          "minimum": 1,
          "title": "Max Embeddings",
          "type": "integer",
        },
        "scan_page_size": {
          "default": 100,
          "minimum": 1,
          "title": "Scan Page Size",
          "type": "integer",
        },
      },
      "title": "EmbeddingMaintenanceOptions",
      "type": "object",
    }
  },
  "additionalProperties": False,
  "properties": {
    "options": {"$ref": "#/$defs/EmbeddingMaintenanceOptions"},
    "profile": {
      "anyOf": [{"type": "integer"}, {"type": "null"}],
      "default": None,
      "title": "Profile",
    },
  },
  "title": "EmbeddingMaintenanceJobParameters",
  "type": "object",
}

MEDIA_INTERPRETATION_PARAMETERS_SCHEMA = {
  "additionalProperties": False,
  "properties": {},
  "title": "MediaInterpretationJobParameters",
  "type": "object",
}

AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA = {
  "additionalProperties": False,
  "properties": {
    "max_seeds": {
      "default": 10,
      "maximum": 100,
      "minimum": 3,
      "title": "Max Seeds",
      "type": "integer",
    }
  },
  "title": "AutomaticOrganizationJobParameters",
  "type": "object",
}

BUILTIN_JOB_TYPES = (
  JobTypeProfile(
    "core.source.collect.v1",
    "Run one ordinary collection command for a configured Source.",
    SOURCE_COLLECT_PARAMETERS_SCHEMA,
    300,
  ),
  JobTypeProfile(
    "core.source.backfill.v1",
    "Run one exact historical collection command for a configured Source.",
    SOURCE_BACKFILL_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.feature_retrieval.lexical.maintain.v1",
    "Maintain missing or stale Block lexical projection records.",
    LEXICAL_MAINTENANCE_PARAMETERS_SCHEMA,
    900,
  ),
  JobTypeProfile(
    "core.feature_retrieval.lexical.rebuild.v1",
    "Rebuild Block lexical records present before invocation.",
    LEXICAL_MAINTENANCE_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.feature_retrieval.lexical.maintain_automatic.v1",
    "Index existing Block content as part of the automatic lexical sweep.",
    LEXICAL_MAINTENANCE_PARAMETERS_SCHEMA,
    900,
  ),
  JobTypeProfile(
    "core.semantic_retrieval.maintain.v1",
    "Maintain missing or stale semantic embedding records.",
    SEMANTIC_MAINTENANCE_PARAMETERS_SCHEMA,
    900,
  ),
  JobTypeProfile(
    "core.semantic_retrieval.rebuild.v1",
    "Rebuild semantic embedding records present before invocation.",
    SEMANTIC_MAINTENANCE_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.media_interpretation.v1",
    "Interpret missing image, audio, and video Blocks through configured Agents.",
    MEDIA_INTERPRETATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.video.explicit.v1",
    "Organize one explicitly selected video, with optional recomputation.",
    {
      "additionalProperties": False,
      "description": "Organize one video, optionally revising an existing interpretation.",
      "properties": {
        "block": {"title": "Block", "type": "integer"},
        "recompute": {"default": False, "title": "Recompute", "type": "boolean"},
      },
      "required": ["block"],
      "title": "VideoOrganizationRequest",
      "type": "object",
    },
    1800,
  ),
  JobTypeProfile(
    "core.organization.video.automatic.v1",
    "Automatically organize bounded video seeds.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.rumination.explicit.v1",
    "Reconsider one explicitly selected Block through rumination.",
    {
      "additionalProperties": False,
      "description": "Explicit request to reconsider one focal Block.",
      "properties": {"block": {"title": "Block", "type": "integer"}},
      "required": ["block"],
      "title": "RuminationRequest",
      "type": "object",
    },
    1800,
  ),
  JobTypeProfile(
    "core.organization.rumination.automatic.v1",
    "Automatically reconsider bounded information seeds through rumination.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.supersession.automatic.v1",
    "Automatically judge bounded scoped-supersession candidates.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.refinement.automatic.v1",
    "Automatically judge bounded non-dominating refinement candidates.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.evidence-stance.automatic.v1",
    "Automatically judge bounded attributable evidence stances.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.synthesis.automatic.v1",
    "Automatically create bounded provenance-preserving syntheses.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.existing-referent-anchoring.automatic.v1",
    "Automatically anchor bounded mentions to existing referents.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.organization.duplicate-assertion.automatic.v1",
    "Automatically judge bounded provenance-aware duplicate assertions.",
    AUTOMATIC_ORGANIZATION_PARAMETERS_SCHEMA,
    1800,
  ),
  JobTypeProfile(
    "core.sink.agent-query.v1",
    "Answer one information need through an enabled Agent Query Sink.",
    {
      "additionalProperties": False,
      "properties": {
        "query": {"minLength": 1, "title": "Query", "type": "string"},
        "sink": {"title": "Sink", "type": "integer"},
      },
      "required": ["sink", "query"],
      "title": "AgentQueryJobParameters",
      "type": "object",
    },
    300,
  ),
)


BUILTIN_STORAGES = (
  StorageProfile(-1, "http", "HTTP", {}),
  StorageProfile(-4, "postgresql_binary", "PostgreSQL Binary", {}),
)

BUILTIN_AI_DIALECTS_BY_ID = {item.id: item for item in BUILTIN_AI_DIALECTS}
BUILTIN_STORAGE_TYPES_BY_ID = {item.id: item for item in BUILTIN_STORAGE_TYPES}
BUILTIN_JOB_TYPES_BY_ID = {item.id: item for item in BUILTIN_JOB_TYPES}
