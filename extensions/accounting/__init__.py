from pydantic import BaseModel

from app.business.extension import ExtensionBase


class AccountingConfig(BaseModel):
  """No installation-specific configuration is required."""


class Extension(ExtensionBase[AccountingConfig], ext_id="accounting"):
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
