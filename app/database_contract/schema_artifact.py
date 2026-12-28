from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .constants import CONTRACT_REVISION


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_ARTIFACT_ROOT = PROJECT_ROOT / "database-contract"
SCHEMA_FILE_NAME = "database-schema.sql"
ROLES_FILE_NAME = "database-roles.sql"
MANIFEST_FILE_NAME = "manifest.json"
RUNTIME_CONTRACT_FILE_NAME = "runtime-contract.json"
SCHEMA_ARTIFACT_FORMAT = 1
SOURCE_REVISION_PATTERN = re.compile(r"^[0-9a-f]{40}$")


def _json_object(filename: str, data: bytes) -> dict[str, object]:
  document = json.loads(data.decode())
  if not isinstance(document, dict):
    raise ValueError(f"{filename} must contain a JSON object")
  return document


def _file_metadata(filename: str, data: bytes) -> dict[str, object]:
  if not data.strip():
    raise ValueError(f"{filename} must not be empty")
  return {
    "path": f"/app/database-contract/{filename}",
    "sha256": sha256(data).hexdigest(),
    "size": len(data),
  }


def create_schema_manifest(
  schema_path: Path,
  roles_path: Path,
  runtime_contract_path: Path,
  source_revision: str,
) -> dict[str, object]:
  """Bind a database dump to the exact runtime contract that produced it."""
  if SOURCE_REVISION_PATTERN.fullmatch(source_revision) is None:
    raise ValueError("source revision must be a 40-character lowercase commit SHA")

  raw = runtime_contract_path.read_bytes()
  runtime_contract = _json_object(runtime_contract_path.name, raw)
  if runtime_contract.get("source_revision") != source_revision:
    raise ValueError("runtime contract source revision does not match the release")

  contract_revision = runtime_contract.get("revision")
  if not isinstance(contract_revision, str) or not contract_revision:
    raise ValueError("runtime contract revision must be a non-empty string")

  return {
    "format": SCHEMA_ARTIFACT_FORMAT,
    "contract_revision": contract_revision,
    "source_revision": source_revision,
    "schema": _file_metadata(SCHEMA_FILE_NAME, schema_path.read_bytes()),
    "roles": _file_metadata(ROLES_FILE_NAME, roles_path.read_bytes()),
    "runtime_contract": _file_metadata(RUNTIME_CONTRACT_FILE_NAME, raw),
  }


def read_schema_manifest(artifact_root: Path = SCHEMA_ARTIFACT_ROOT) -> dict[str, object]:
  """Verify and return the schema evidence embedded in this service image."""
  manifest = _json_object(
    MANIFEST_FILE_NAME, (artifact_root / MANIFEST_FILE_NAME).read_bytes()
  )
  version = manifest.get("format")
  if isinstance(version, bool) or version != SCHEMA_ARTIFACT_FORMAT:
    raise ValueError("unsupported database schema artifact format")
  if manifest.get("contract_revision") != CONTRACT_REVISION:
    raise ValueError("database schema artifact contract revision does not match runtime")

  source_revision = manifest.get("source_revision")
  if not isinstance(source_revision, str):
    raise ValueError("database schema artifact source revision is missing")
  if SOURCE_REVISION_PATTERN.fullmatch(source_revision) is None:
    raise ValueError("database schema artifact source revision is invalid")
  runtime_source_revision = os.getenv("INKCRE_SOURCE_REVISION", "unknown")
  if runtime_source_revision not in {"unknown", source_revision}:
    raise ValueError("database schema artifact source revision does not match runtime")

  def verify(key: str, filename: str, label: str) -> bytes:
    metadata = manifest.get(key)
    prefix = f"database {label} artifact"
    if not isinstance(metadata, dict):
      raise ValueError(f"{prefix} metadata is missing")
    data = (artifact_root / filename).read_bytes()
    expected = _file_metadata(filename, data)
    if metadata.get("path") != expected["path"]:
      raise ValueError(f"{prefix} path is invalid")
    suffix = "" if key == "runtime_contract" else " its manifest"
    if metadata.get("sha256") != expected["sha256"]:
      raise ValueError(f"{prefix} digest does not match{suffix}")
    size = metadata.get("size")
    if isinstance(size, bool) or size != expected["size"]:
      raise ValueError(f"{prefix} size does not match{suffix}")
    return data

  verify("schema", SCHEMA_FILE_NAME, "schema")
  verify("roles", ROLES_FILE_NAME, "role")
  data = verify("runtime_contract", RUNTIME_CONTRACT_FILE_NAME, "runtime contract")
  runtime_contract = _json_object(RUNTIME_CONTRACT_FILE_NAME, data)
  if runtime_contract.get("revision") != manifest["contract_revision"]:
    raise ValueError("embedded runtime and schema contract revisions differ")
  if runtime_contract.get("source_revision") != source_revision:
    raise ValueError("embedded runtime and schema source revisions differ")
  return manifest
