import pydantic

from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.main import StarsGraphForm

from .inspection import decode_text, decode_unicode_bytes
from .label import format_label
from .main import Draftable, Resolver, TextProjectionContext


class MarkdownDraftInput(pydantic.BaseModel):
  """Resolver-native input for drafting one Markdown Block."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  text: str


class MarkdownResolver(
  Resolver[str, str | bytes], Draftable[MarkdownDraftInput], rso_type="core.markdown.v1"
):
  draft_description = "Create one Markdown semantic content Block."
  _get_solved_content = decode_text(decode_unicode_bytes)

  @classmethod
  def create_graph(cls, input: str | MarkdownDraftInput) -> StarsGraphForm:
    text = input.text if isinstance(input, MarkdownDraftInput) else input
    return StarsGraphForm(block=BlockForm(resolver=cls.__rsotype__, content=text))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    return await self.get_solved_content(
      refresh=refresh, materialize_missing=materialize_missing
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label(
      "markdown",
      await self.get_text(refresh=refresh, materialize_missing=False),
      first_line=True,
    )
