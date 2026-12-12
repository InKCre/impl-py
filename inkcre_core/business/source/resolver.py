import asyncio
import typing
import pydantic

from inkcre_core.context import execution_scope
from inkcre_core.business.info_base.resolver.label import format_label
from inkcre_core.business.info_base.resolver.main import (
  ExternalResolverMethod,
  Resolver,
  TextProjectionContext,
)

from .search import (
  SOURCE_SEARCH_INLINE_BYTES,
  SOURCE_SEARCH_TIMEOUT,
  SourceSearchError,
  SourceSearchInput,
  SourceSearchPage,
  SourceTextSearchInput,
)


SOURCE_RESOLVER_ID = "core.source.v1"
SOURCE_SEARCH_METHOD = "search"


class SourceContent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")

  id: int
  type: str
  nickname: str | None = None


class SourceResolver(Resolver[SourceContent, str], rso_type=SOURCE_RESOLVER_ID):
  has_external_methods = True

  async def external_methods(self) -> tuple[ExternalResolverMethod, ...]:
    from .main import SourceManager

    target = await SourceManager.search_target(self.block_id)
    if target is None:
      return ()
    source, handler = target

    async def invoke(arguments: pydantic.BaseModel) -> dict[str, typing.Any]:
      options = typing.cast(SourceSearchInput, arguments)
      try:
        with execution_scope(type(handler)) as admitted:
          if not admitted:
            raise SourceSearchError("unavailable", "Source is inactive on this Peer")
          async with asyncio.timeout(SOURCE_SEARCH_TIMEOUT):
            page = await handler.search(source, options)
      except TimeoutError:
        raise SourceSearchError("timeout", "Source search timed out") from None
      except SourceSearchError:
        raise
      except Exception:
        raise SourceSearchError("unavailable", "Source search failed") from None
      if not isinstance(page, SourceSearchPage) or len(page.hits) > options.limit:
        raise SourceSearchError(
          "invalid_result", "Source exceeded the requested result limit"
        )
      if len(page.model_dump_json().encode()) > SOURCE_SEARCH_INLINE_BYTES:
        raise SourceSearchError(
          "invalid_result", "Source search result exceeds the inline budget"
        )
      return {"source": f"block:{self.block_id}", **page.model_dump(mode="json")}

    return (
      ExternalResolverMethod(
        name=SOURCE_SEARCH_METHOD,
        description="Search this Source using its configured access context.",
        input_model=handler.search_input,
        invoke=invoke,
        accepts_text_query=issubclass(handler.search_input, SourceTextSearchInput),
      ),
    )

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SourceContent:
    del materialize_missing
    return SourceContent.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    source = await self.get_solved_content(
      refresh=refresh,
      materialize_missing=materialize_missing,
    )
    name = f" named {source.nickname}" if source.nickname else ""
    return f"Source {source.id}{name} uses {source.type}."

  async def get_label(self, *, refresh: bool = False) -> str:
    source = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    return format_label("source", source.nickname or source.type)
