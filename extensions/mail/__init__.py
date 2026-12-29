import fastapi
import pydantic

from app.business.extension.main import ExtensionBase
from app.business.info_base.services import BlockService
from app.business.info_base.resolver import ResolverManager
from app.business.peer import PeerHTTPInbound
from app.schemas.info_base.block import BlockModel

from .live_search import SearchSessions
from .schema import MailboxExclusionPolicy, MimePartMaterializeRequest


MAIL_MIME_PART_MATERIALIZE_CAPABILITY = "extensions.mail.mime_part.materialize.v1"
MAIL_MIME_PART_INBOUND = PeerHTTPInbound(
  capability=MAIL_MIME_PART_MATERIALIZE_CAPABILITY,
  method="POST",
  path="/mail/mime-parts/materialize",
)


class MailExtensionConfig(pydantic.BaseModel):
  """Deployment defaults inherited once by newly used Mail Sources."""

  model_config = pydantic.ConfigDict(extra="forbid")

  default_excluded_mailboxes: MailboxExclusionPolicy = pydantic.Field(
    default_factory=MailboxExclusionPolicy
  )


class Extension(
  ExtensionBase[MailExtensionConfig],
  ext_id="mail",
  config_cls=MailExtensionConfig,
):
  """Collect and solve Mail without introducing a Mail-specific browsing surface."""

  search_sessions: SearchSessions | None = None

  @classmethod
  def python_program(cls):
    from .correspondence import PROGRAM

    return PROGRAM

  @classmethod
  def _init_resolvers(cls) -> None:
    from . import resolver as resolver_module  # noqa: F401

  @classmethod
  def _init_sources(cls) -> None:
    from .source import Source  # noqa: F401
    from .archive_source import ArchiveSource  # noqa: F401

  @classmethod
  async def on_start_async(cls, app):
    from inkcre_core.business.job import JobManager

    from . import management  # noqa: F401

    await super().on_start_async(app)
    await JobManager.sync_job_types()
    cls.search_sessions = SearchSessions()

  @classmethod
  async def on_close(cls) -> None:
    if cls.search_sessions is not None:
      cls.search_sessions.close()
      cls.search_sessions = None
    await super().on_close()

  @classmethod
  def peer_inbounds(cls):
    return (MAIL_MIME_PART_INBOUND,)

  @classmethod
  def _register_apis(cls, router: fastapi.APIRouter) -> None:
    from .drafts import register_draft_apis

    register_draft_apis(router)

    @router.post("/mime-parts/materialize")
    async def materialize_mime_part(
      body: MimePartMaterializeRequest,
    ) -> BlockModel:
      block = await BlockService.get(body.block)
      if block is None:
        raise fastapi.HTTPException(status_code=404, detail="MIME part Block not found")
      resolver = ResolverManager.get(block)
      if resolver.__rsotype__ != "extensions.mail.mime_part.v1":
        raise fastapi.HTTPException(status_code=422, detail="Block is not a Mail MIME part")
      solved = await resolver.get_solved_content(materialize_missing=True)
      child = getattr(solved, "content", None)
      if child is None:
        raise fastapi.HTTPException(status_code=409, detail="MIME part is unavailable")
      return child.block
