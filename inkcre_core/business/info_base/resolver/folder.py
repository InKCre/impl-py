"""A folder is an inline description and outgoing membership relations."""

from pydantic import BaseModel, ConfigDict

from .contracts import TextProjectionContext
from .main import Resolver

FOLDER_RESOLVER = "core.files.folder.v1"
CONTAINS_RELATION = "contains"


class FolderContent(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True)

  name: str
  path: str
  origin: str | None = None


class FolderListing(BaseModel):
  folder: FolderContent
  members: tuple[int, ...]


class FolderResolver(Resolver[FolderListing, str], rso_type=FOLDER_RESOLVER):
  async def _folder(self, refresh: bool) -> FolderContent:
    return FolderContent.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> FolderListing:
    links = await self.get_relations(include_in=False, refresh=refresh)
    return FolderListing(
      folder=await self._folder(refresh),
      members=tuple(
        sorted(link.to_ for link in links if link.content == CONTAINS_RELATION)
      ),
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    return (await self._folder(refresh)).name

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    folder = await self._folder(refresh)
    return folder.path or folder.name
