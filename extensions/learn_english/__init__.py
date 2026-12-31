import sqlmodel
from app.business.extension.main import ExtensionBase


class LearnEnglishConfig(sqlmodel.SQLModel): ...


class Extension(ExtensionBase[LearnEnglishConfig], ext_id="learn-english"):
  @classmethod
  def _init_resolvers(cls):
    from .resolver import LexicalResolver  # noqa: F401
