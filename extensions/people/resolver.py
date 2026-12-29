from inkcre_core.business.info_base.resolver import Resolver, TextProjectionContext
from inkcre_core.business.info_base.resolver.label import format_label

from .identity import PERSON, Person


class PersonResolver(Resolver[Person, str], rso_type=PERSON):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True) -> Person:
    return Person.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ) -> str:
    return (await self.get_solved_content(refresh=refresh)).name

  async def get_label(self, *, refresh=False) -> str:
    return format_label("person", await self.get_text(refresh=refresh))
