from app.business.info_base.resolver.label import format_label
from app.business.info_base.resolver.main import (
  Draftable,
  JSONResolver,
  TextProjectionContext,
)
from app.schemas.info_base.block import BlockForm
from app.schemas.info_base.main import StarsGraphForm

from .schema import LexicalItem


class LexicalResolver(
  JSONResolver[LexicalItem],
  Draftable[LexicalItem],
  rso_type="extensions.learn_english.lexical.v1",
):
  """Resolver for english lexical like words, phrases, idioms, etc.

  Raw content is :class:`str` (JSON string).
  Solved content is :math:`schema.LexicalItem`.

  Relation of the block:
  - synonyms
  - antonyms
  - etymology
  - deliberate practice
  - in:<lang>
  """

  draft_description = (
    "Create one English lexical item such as a word, phrase, or idiom, "
    "with optional parts of speech."
  )

  @classmethod
  def create_graph(cls, input: LexicalItem) -> StarsGraphForm:
    return StarsGraphForm(
      block=BlockForm(
        resolver=cls.__rsotype__,
        content=input.model_dump_json(),
      )
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    return (
      await self.get_solved_content(
        refresh=refresh,
        materialize_missing=materialize_missing,
      )
    ).text

  async def get_label(self, *, refresh: bool = False) -> str:
    content = await self.get_solved_content(
      refresh=refresh,
      materialize_missing=False,
    )
    return format_label("lexical item", content.text)
