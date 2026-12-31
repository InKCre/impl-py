import uuid

import pydantic

from inkcre_core.database_contract.storage import (
  PostgreSQLBinaryStorageConfig as PostgreSQLBinaryStorageConfig,
)
from .main import WritableStorage
from inkcre_core.persistence.info_base.storage import StorageRepository


_BLOB_ID = pydantic.TypeAdapter(uuid.UUID)


class PostgreSQLBlobPointer(pydantic.BaseModel, extra="ignore"):
  """Minimum pointer fields accepted from storage-backed block content."""

  blob_id: uuid.UUID


class StorageBlobNotFoundError(LookupError):
  pass


class PostgreSQLBinaryStorage(
  WritableStorage[PostgreSQLBinaryStorageConfig, bytes],
  stg_type="postgresql_binary",
  config_cls=PostgreSQLBinaryStorageConfig,
):
  """Store raw bytes in the protocol database and return an opaque UUID pointer."""

  def serialize_pointer(self, pointer: object) -> str:
    blob_id = _BLOB_ID.validate_python(pointer)
    return PostgreSQLBlobPointer(blob_id=blob_id).model_dump_json()

  async def read_content(
    self, block_content: str, storage: StorageRepository, *, lock: bool = False
  ) -> bytes:
    pointer = PostgreSQLBlobPointer.model_validate_json(block_content)
    content = await storage.read_blob(pointer.blob_id, lock=lock)
    if content is None:
      raise StorageBlobNotFoundError(f"Storage blob {pointer.blob_id} not found")
    return content

  async def write_content(self, content: bytes, storage: StorageRepository) -> uuid.UUID:
    return await storage.create_blob(content)

  async def update_content(
    self, block_content: str, content: bytes, storage: StorageRepository
  ) -> bool:
    pointer = PostgreSQLBlobPointer.model_validate_json(block_content)
    return await storage.update_blob(pointer.blob_id, content)

  async def delete_content(self, block_content: str, storage: StorageRepository) -> bool:
    pointer = PostgreSQLBlobPointer.model_validate_json(block_content)
    return await storage.delete_blob(pointer.blob_id)
