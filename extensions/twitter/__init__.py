import typing

from fastapi import APIRouter, params
from pydantic import Field
import sqlmodel

from app.business.extension.main import ExtensionBase
from app.business.info_base.resolver import ResolverManager
from app.business.source import SourceManager
from inkcre_core.schemas.info_base.storage import StorageID


class TwitterExtensionConfig(sqlmodel.SQLModel):
  backend: typing.Literal["official", "twikit"] = Field(
    default="official",
    description="Only official OAuth collects bookmarks. For legacy twikit setups, "
    "save the application in X setup and authorize the account.",
  )
  client_id: str = ""
  client_secret: str = ""
  media_storage_id: StorageID | None = Field(
    default=None,
    strict=True,
    ge=-(2**31),
    lt=2**31,
    description="Writable Storage or pool used to save newly captured X media.",
  )


from .setup_flow import TwitterExtensionState


class Extension(
  ExtensionBase[TwitterExtensionConfig, TwitterExtensionState], ext_id="twitter"
):
  @classmethod
  def _init_resolvers(cls):
    from .resolver import (
      ArchiveMediaResolver,
      ArchivePostResolver,
      ArchiveUserResolver,
      TweetResolver,
    )

    ResolverManager.register_resolver(TweetResolver)
    ResolverManager.register_resolver(ArchivePostResolver)
    ResolverManager.register_resolver(ArchiveUserResolver)
    ResolverManager.register_resolver(ArchiveMediaResolver)

  @classmethod
  def _init_sources(cls):
    from .bookmark import Source as BookmarkSource

    SourceManager.add_source_type(BookmarkSource)

  @classmethod
  async def on_start_async(cls, app):
    from inkcre_core.business.job import JobManager

    from . import media_collection  # noqa: F401

    from inkcre_core.persistence.info_base.uow import graph_uow
    from .reconcile import normalize_media_availability

    async with graph_uow() as uow:
      await normalize_media_availability(uow)
    await super().on_start_async(app)
    await JobManager.sync_job_types()

  @classmethod
  def _register_apis(cls, router: APIRouter):
    from .setup_flow import register_setup_routes
    from .archive_http import router as archive_http_router
    from .archive_session import ARCHIVE_PREFIX
    from .media_storage import register_media_route

    register_setup_routes(router)
    register_media_route(router)
    router.include_router(archive_http_router, prefix=ARCHIVE_PREFIX)

  @classmethod
  def api_dependencies(cls) -> list[params.Depends]:
    """Setup, media and session exchange require Peer JWT on their own routes."""
    return []
