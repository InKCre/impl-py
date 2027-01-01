from pydantic import BaseModel, ConfigDict

from app.business.extension import ExtensionBase


class WebDAVConfig(BaseModel):
  model_config = ConfigDict(extra="forbid")


class Extension(ExtensionBase[WebDAVConfig], ext_id="webdav", config_cls=WebDAVConfig):
  @classmethod
  def _init_sources(cls) -> None:
    from . import source  # noqa: F401

  @classmethod
  def _init_resolvers(cls) -> None:
    from . import resolver  # noqa: F401

  @classmethod
  def _register_apis(cls, router) -> None:
    from .api import api

    router.include_router(api)
