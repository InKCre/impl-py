"""Sources opt into expanding a link already present in an archived material."""

import abc
from typing import Any


class LinkedMaterialSource(abc.ABC):
  @abc.abstractmethod
  async def linked_materials(
    self, block_id: int, *, url: str | None
  ) -> list[dict[str, Any]]:
    """List candidates offline, or rederive and collect one exact candidate.

    The Source owns membership, destination selection and persistence. A caller
    cannot supply a new destination, credentials or a model configuration.
    """
