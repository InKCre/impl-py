"""Telegram direct private delivery inbox Extension."""

import secrets

import fastapi
import pydantic
import telegram

from app.business.extension.main import ExtensionBase, PublicHTTPRoute
from app.business.info_base.services import BlockService
from app.business.info_base.resolver import ResolverManager
from app.business.peer import PeerHTTPInbound
from app.business.source import SourceManager
from app.middleware import require_peer_jwt
from app.schemas.info_base.block import BlockModel

from .resolver import (
  ATTACHMENT_RESOLVER,
  TelegramAttachmentResolver,
  TelegramMaterializationUnavailable,
)
from .schema import TelegramAttachmentMaterializeRequest, TelegramSourceConfig


TELEGRAM_ATTACHMENT_MATERIALIZE_CAPABILITY = "extensions.telegram.attachment.materialize.v1"
TELEGRAM_ATTACHMENT_MATERIALIZE_INBOUND = PeerHTTPInbound(
  capability=TELEGRAM_ATTACHMENT_MATERIALIZE_CAPABILITY,
  method="POST",
  path="/telegram/attachments/materialize",
)


class TelegramExtensionConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid")


class Extension(
  ExtensionBase[TelegramExtensionConfig],
  ext_id="telegram",
  config_cls=TelegramExtensionConfig,
):
  """Collect useful content sent directly to one sender-bound Telegram bot."""

  @classmethod
  def _init_resolvers(cls) -> None:
    from . import resolver as resolver_module  # noqa: F401

  @classmethod
  def _init_sources(cls) -> None:
    from .source import Source  # noqa: F401

  @classmethod
  def peer_inbounds(cls):
    return (TELEGRAM_ATTACHMENT_MATERIALIZE_INBOUND,)

  @classmethod
  def api_dependencies(cls):
    return []

  @classmethod
  def public_http_routes(cls) -> tuple[PublicHTTPRoute, ...]:
    return (PublicHTTPRoute(method="POST", path="/webhook"),)

  @classmethod
  def _register_apis(cls, router: fastapi.APIRouter) -> None:
    from .source import Source

    @router.post("/webhook", status_code=204)
    async def webhook(source_id: int, request: fastapi.Request) -> None:
      supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
      if not supplied:
        raise fastapi.HTTPException(status_code=401, detail="Webhook authentication failed")
      source = await SourceManager.get(source_id)
      if source is None or source.type != f"{Source.__module__}.{Source.__qualname__}":
        raise fastapi.HTTPException(status_code=401, detail="Webhook authentication failed")
      setup = TelegramSourceConfig.model_validate(source.config)
      secret = setup.webhook_secret
      if (
        setup.mode != "webhook"
        or secret is None
        or not secrets.compare_digest(supplied.encode(), secret.encode())
      ):
        raise fastapi.HTTPException(status_code=401, detail="Webhook authentication failed")
      try:
        payload = await request.json()
        if (
          not isinstance(payload, dict)
          or type(payload.get("update_id")) is not int
          or payload["update_id"] < 0
        ):
          raise ValueError("Invalid Telegram update_id")
        update = telegram.Update.de_json(payload, None)
      except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise fastapi.HTTPException(
          status_code=400, detail="Invalid Telegram update"
        ) from error
      if update is None:
        raise fastapi.HTTPException(status_code=400, detail="Invalid Telegram update")
      await Source(source_id).receive(update, setup)

    @router.post(
      "/attachments/materialize", dependencies=[fastapi.Depends(require_peer_jwt)]
    )
    async def materialize_attachment(
      body: TelegramAttachmentMaterializeRequest,
    ) -> BlockModel:
      block = await BlockService.get(body.block)
      if block is None:
        raise fastapi.HTTPException(status_code=404, detail="attachment Block not found")
      resolver = ResolverManager.get(block)
      if resolver.__rsotype__ != ATTACHMENT_RESOLVER:
        raise fastapi.HTTPException(
          status_code=422, detail="Block is not a Telegram attachment"
        )
      try:
        return await TelegramAttachmentResolver(block).materialize_content()
      except TelegramMaterializationUnavailable as error:
        raise fastapi.HTTPException(status_code=409, detail=str(error)) from error
