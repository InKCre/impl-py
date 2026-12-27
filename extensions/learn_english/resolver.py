from app.business.info_base.resolver.label import format_label
from app.business.info_base.resolver import DocumentResolver, Draftable
from app.schemas.info_base.block import BlockForm
from app.schemas.info_base.main import StarsGraphForm

from .schema import LexicalItem


class LexicalResolver(
  DocumentResolver[LexicalItem, str],
  Draftable[LexicalItem],
  rso_type="extensions.learn_english.lexical.v1",
):
  """An English lexical item with optional parts of speech.

  Its language, synonyms, antonyms, etymology and practice links are graph relations.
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

  def text_from(self, content: LexicalItem) -> str:
    return content.text

  def label_from(self, content: LexicalItem) -> str:
    return format_label("lexical item", content.text)
