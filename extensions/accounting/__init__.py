from pydantic import BaseModel

from app.business.extension import ExtensionBase


class AccountingConfig(BaseModel):
  """No installation-specific configuration is required."""


class Extension(
  ExtensionBase[AccountingConfig], ext_id="accounting", config_cls=AccountingConfig
):
  @classmethod
  def python_program(cls):
    from .program import PROGRAM

    return PROGRAM

  @classmethod
  def python_program_for_blocks(cls, blocks: frozenset[int]):
    from .program import for_books

    return for_books(blocks)

  @classmethod
  def api_dependencies(cls):
    from fastapi import Depends

    from app.middleware import require_peer_jwt

    return [Depends(require_peer_jwt)]

  @classmethod
  def _register_apis(cls, router):
    from .api import api

    router.include_router(api)

  @classmethod
  def _init_resolvers(cls):
    from . import resolver  # noqa: F401

  @classmethod
  async def on_start_async(cls, app):
    from inkcre_core.business.job import JobManager

    from . import import_jobs  # noqa: F401

    await super().on_start_async(app)
    await JobManager.sync_job_types()
