from typing import Annotated

import pydantic

from .inspection import decode_text, decode_unicode_bytes
from .label import format_label
from .main import Draftable, Resolver, TextProjectionContext


class TextDraftInput(pydantic.BaseModel):
  """Resolver-native input for drafting one plain-text Block."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  text: str


class TextPage(pydantic.BaseModel):
  text: str
  next_offset: int | None


class TextResolver(
  Resolver[str, str | bytes], Draftable[TextDraftInput], rso_type="core.text.v1"
):
  draft_description = "Create one ordinary plain-text semantic content Block."

  @classmethod
  def create_graph(cls, input: str | TextDraftInput):
    from inkcre_core.schemas.info_base.block import BlockForm
    from inkcre_core.schemas.info_base.main import StarsGraphForm

    text = input.text if isinstance(input, TextDraftInput) else input
    return StarsGraphForm(block=BlockForm(resolver=cls.__rsotype__, content=text))

  _get_solved_content = decode_text(decode_unicode_bytes)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context
    return await self.get_solved_content(
      refresh=refresh,
      materialize_missing=materialize_missing,
    )

  async def get_text_page(
    self, *, offset: Annotated[int, pydantic.Field(ge=0)] = 0
  ) -> TextPage:
    """Read up to 8,000 characters at offset. Continue at next_offset until null."""
    text = await self.get_text(materialize_missing=False)
    end = offset + 8000
    return TextPage(text=text[offset:end], next_offset=end if end < len(text) else None)

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label(
      "text",
      await self.get_text(refresh=refresh, materialize_missing=False),
      first_line=True,
    )
