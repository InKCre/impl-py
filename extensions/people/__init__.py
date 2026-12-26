from pydantic import BaseModel

from app.business.extension import ExtensionBase


class PeopleConfig(BaseModel):
  """No external credentials or connections."""


class Extension(ExtensionBase[PeopleConfig], ext_id="people", config_cls=PeopleConfig):
  @classmethod
  def python_program(cls):
    from .program import PROGRAM

    return PROGRAM

  @classmethod
  def _init_resolvers(cls):
    from . import resolver  # noqa: F401
