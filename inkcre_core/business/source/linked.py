"""An optional target-side capability. The referring Block may belong to any Source."""

import abc


class ReferenceSource(abc.ABC):
  @classmethod
  @abc.abstractmethod
  def accepts_reference(cls, url: str) -> bool:
    """Recognize a native identity without network access."""

  @classmethod
  @abc.abstractmethod
  async def find_reference(cls, url: str) -> int | None:
    """Resolve a known identity in the local graph without external access."""

  @abc.abstractmethod
  async def fetch_reference(self, url: str) -> int:
    """Collect just the requested target with this Source's own access."""
