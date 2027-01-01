from abc import abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
import logging
from uuid import UUID

import sqlmodel

from inkcre_core.persistence.info_base.storage import StorageRepository

from .main import WritableStorage

logger = logging.getLogger(__name__)


def serialize_uuid_pointer(pointer: str) -> str:
  parsed = UUID(pointer)
  if parsed.version != 4 or str(parsed) != pointer:
    raise ValueError("Storage object pointer must be a canonical UUIDv4")
  return pointer


class ExternalWritableStorage[ConfigT: sqlmodel.SQLModel](WritableStorage[ConfigT, bytes]):
  @abstractmethod
  async def get_raw_content(self, block_content: str) -> bytes: ...

  async def read_content(self, block_content: str, storage: StorageRepository) -> bytes:
    return await self.get_raw_content(block_content)

  @abstractmethod
  async def write_content(
    self, content: bytes, storage: StorageRepository | None
  ) -> str: ...

  @abstractmethod
  async def delete_content(
    self, block_content: str, storage: StorageRepository | None
  ) -> bool: ...

  async def discard_unused(self, pointer: str) -> None:
    try:
      if await self.delete_content(pointer, None):
        return
      reason = "declined"
    except Exception as error:
      reason = type(error).__name__
    logger.warning(
      "Could not discard unused object in storage %s (%s)", self.storage_id, reason
    )

  @asynccontextmanager
  async def prepare_write(
    self, content: bytes
  ) -> AsyncGenerator[Callable[[StorageRepository], Awaitable[str]], None]:
    pointer = self.serialize_pointer(await self.write_content(content, None))
    adopted = False

    async def pointer_for(repository: StorageRepository) -> str:
      nonlocal adopted
      adopted = True
      return pointer

    try:
      yield pointer_for
    finally:
      if not adopted:
        await self.discard_unused(pointer)
