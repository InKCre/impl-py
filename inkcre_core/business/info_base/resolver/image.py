from dataclasses import dataclass
from io import BytesIO

from PIL import Image, UnidentifiedImageError
import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.schemas.ai import ImageContentPart
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.main import OutArcForm, StarsGraphForm
from inkcre_core.schemas.info_base.relation import RelationForm

from .contracts import ResolverContentError
from .inspection import (
  ByteContentFacts,
  detect_media_type,
  inspect_bytes,
  file_text,
)
from .main import Resolver
from .materialization import read_media_text


IMAGE_RESOLVER_CONFIG_KEY = "core.resolver.image"
IMAGE_RESOLVER_CONFIG_SCHEMA = "core.resolver.image.config.v1"


class ImageResolverConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  text_model: int


_CONFIG = DeploymentConfig(
  IMAGE_RESOLVER_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, ImageResolverConfig
)


@dataclass(frozen=True, slots=True)
class ImageSolvedContent(ByteContentFacts):
  format: str | None
  width: int | None
  height: int | None
  frame_count: int | None

  async def content_part(self, resolver: Resolver) -> ImageContentPart | None:
    mime_type = self.media_type("image", self.format)
    if mime_type is None:
      return None
    return ImageContentPart(
      data=self.content, mime_type=mime_type, transfer_url=await resolver.get_transfer_url()
    )


def _inspect_image(content: bytes) -> ImageSolvedContent:
  try:
    with Image.open(BytesIO(content)) as image:
      image_format = image.format.lower() if image.format else None
      width, height = image.size
      frame_count = getattr(image, "n_frames", None)
      image.verify()
  except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as error:
    raise ResolverContentError("core.image.v1", "invalid image") from error
  return ImageSolvedContent(
    content=content,
    byte_size=len(content),
    detected_media_type=detect_media_type(content),
    format=image_format,
    width=width,
    height=height,
    frame_count=frame_count,
  )


class ImageResolver(
  Resolver[ImageSolvedContent, bytes],
  rso_type="core.image.v1",
):
  media_kind = "image"
  materializes_lexical_children = True

  @classmethod
  def create_graph(cls, url: str, alt_text: str | None = None) -> StarsGraphForm:
    from .text import TextResolver

    return StarsGraphForm(
      block=BlockForm(resolver=cls.__rsotype__, content=url, storage=-1),
      out_arcs=(
        OutArcForm(
          relation=RelationForm(content="alt:text"),
          to_graph=TextResolver.create_graph(alt_text),
        ),
      )
      if alt_text
      else (),
    )

  _get_solved_content = inspect_bytes(_inspect_image)
  get_text = file_text

  async def get_faithful_text(
    self, *, refresh: bool = False, materialize_missing: bool = False
  ) -> str | None:
    """Read saved image text. With materialize_missing=true, extract and save it."""
    config = await _CONFIG.get() if materialize_missing else None
    return await read_media_text(
      self, "text", config.text_model if config else None, refresh=refresh
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "image"
