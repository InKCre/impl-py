from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
from typing import Literal, cast

import av
import pydantic

from inkcre_core.business.deployment_config import (
  DeploymentConfigManager,
  DeploymentConfigService,
)
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockID, BlockModel
from inkcre_core.schemas.info_base.main import StarsGraphForm

from . import video_faithful
from .audio import _container_name, _duration_ms, _primary_stream
from .contracts import (
  ResolverContentError,
  TextProjectionContext,
  UnsupportedResolverCapability,
)
from .inspection import (
  ByteContentFacts,
  detect_media_type,
  format_lexical_facts,
  inspect_bytes,
)
from .main import Resolver, ResolverManager
from .materialization import latest_text_child, materialize_text_child
from .subtitle_lookup import OpenSubtitlesLookupConfig
from .video_media import (
  SubtitleCue,
  extract_embedded_subtitle_cues,
  VideoKeyframe,
)


VIDEO_RESOLVER_CONFIG_KEY = "core.resolver.video"
VIDEO_RESOLVER_CONFIG_SCHEMA = "core.resolver.video.config.v1"


class VideoResolverConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

  text_model: int | None = None
  transcript_model: int | None = None
  subtitle_lookup: OpenSubtitlesLookupConfig | None = None


DeploymentConfigManager.register_schema(
  VIDEO_RESOLVER_CONFIG_SCHEMA, VideoResolverConfig, keys=(VIDEO_RESOLVER_CONFIG_KEY,)
)


@dataclass(frozen=True, slots=True)
class VideoSolvedContent(ByteContentFacts):
  container: str | None
  video_codec: str | None
  duration_ms: int | None
  width: int | None
  height: int | None
  frame_rate: float | None
  subtitles: tuple[str, ...]
  subtitle_cues: tuple[SubtitleCue, ...] = ()
  has_audio: bool = False


class VideoFaithfulText(pydantic.BaseModel):
  """The latest available source-faithful text for each video role."""

  subtitle: str | None = None
  transcript: str | None = None
  text: str | None = None


VideoTextRole = Literal["subtitle", "transcript", "text"]
_FAITHFUL_ROLES: tuple[VideoTextRole, ...] = ("subtitle", "transcript", "text")


class VideoTextChannel(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  role: VideoTextRole
  block_id: BlockID
  total_chars: int


class VideoFaithfulTextIndex(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  channels: tuple[VideoTextChannel, ...]


@dataclass(frozen=True, slots=True)
class PreparedVideo:
  faithful_text: VideoFaithfulText
  channel_blocks: dict[VideoTextRole, BlockID]
  solved: VideoSolvedContent | None
  title_hint: str | None
  keyframes: tuple[VideoKeyframe, ...]

  def text_channels(self) -> VideoFaithfulTextIndex:
    channels = []
    for role, block_id in self.channel_blocks.items():
      text = getattr(self.faithful_text, role) or ""
      channels.append(
        VideoTextChannel(
          role=role,
          block_id=block_id,
          total_chars=len(text),
        )
      )
    return VideoFaithfulTextIndex(channels=tuple(channels))


_RELATION_LIMIT = 20


def _frame_rate(rate: Fraction | None) -> float | None:
  return float(rate) if rate is not None else None


def _inspect_video(content: bytes) -> VideoSolvedContent:
  try:
    with av.open(BytesIO(content), mode="r") as container:
      stream = _primary_stream(container.streams.video)
      if stream is None:
        raise ResolverContentError("core.video.v1", "no video stream")
      codec = stream.codec_context
      subtitle_cues = extract_embedded_subtitle_cues(container)
      facts = VideoSolvedContent(
        content=content,
        byte_size=len(content),
        detected_media_type=detect_media_type(content),
        container=_container_name(container.format.name),
        video_codec=codec.name,
        duration_ms=_duration_ms(container, stream),
        width=codec.width,
        height=codec.height,
        frame_rate=_frame_rate(stream.average_rate),
        subtitles=tuple(cue.text for cue in subtitle_cues),
        subtitle_cues=subtitle_cues,
        has_audio=bool(container.streams.audio),
      )
  except ResolverContentError:
    raise
  except (av.FFmpegError, OSError, ValueError) as error:
    raise ResolverContentError("core.video.v1", "invalid video") from error
  return facts


class VideoResolver(
  Resolver[VideoSolvedContent, bytes],
  rso_type="core.video.v1",
):
  materializes_lexical_children = True

  @classmethod
  def create_graph(cls, url: str) -> StarsGraphForm:
    return StarsGraphForm(
      block=BlockForm(resolver=cls.__rsotype__, content=url, storage=-1)
    )

  _get_solved_content = inspect_bytes(_inspect_video)

  async def _read_faithful_children(self) -> dict[VideoTextRole, BlockModel]:
    async with graph_uow() as uow:
      return {
        role: child
        for role in _FAITHFUL_ROLES
        if (child := await latest_text_child(self.block_id, role, uow)) is not None
      }

  async def _child_text(self, role: str, child: BlockModel) -> str | None:
    if child.resolver == "core.text.v1" and child.storage is None:
      return child.content if child.content.strip() else None
    with video_faithful.channel_attempt(self.block_id, role):
      text = await ResolverManager.get(child).get_text(materialize_missing=False)
      return text if text and text.strip() else None

  async def _subtitle_context(
    self, *, include_subtitle_neighbors: bool
  ) -> tuple[tuple[BlockModel, ...], str | None, dict[BlockID, str]]:
    block_id = self.block_id
    async with graph_uow() as uow:
      incoming = await uow.relations.get_endpoint_page(
        (block_id,), endpoint="to", limit=_RELATION_LIMIT
      )
      outgoing = await uow.relations.get_endpoint_page(
        (block_id,), endpoint="from", limit=_RELATION_LIMIT
      )
      parents = tuple(
        dict.fromkeys(edge.from_ for edge in incoming if edge.from_ != block_id)
      )
      siblings = (
        await uow.relations.get_endpoint_page(
          parents, endpoint="from", limit=_RELATION_LIMIT
        )
        if include_subtitle_neighbors
        else ()
      )
      direct_ids = tuple(dict.fromkeys((*[edge.to_ for edge in outgoing], *parents)))
      title_ids = (
        *parents,
        *(
          edge.to_
          for edge in outgoing
          if edge.content.casefold() in {"title", "filename", "file name"}
        ),
      )
      derived_ids = {edge.to_ for edge in outgoing if edge.content in _FAITHFUL_ROLES}
      excluded = {block_id} | {
        edge.to_ for edge in outgoing if edge.content == "interpretation"
      }
      subtitle_ids = (
        tuple(
          other
          for other in dict.fromkeys((*direct_ids, *(edge.to_ for edge in siblings)))
          if other not in excluded
        )
        if include_subtitle_neighbors
        else ()
      )
      blocks = {
        item.id: item for item in await uow.blocks.get_many((*title_ids, *subtitle_ids))
      }
    labels = {}
    for other in dict.fromkeys((*title_ids, *subtitle_ids)):
      if other in blocks:
        with video_faithful.channel_attempt(block_id, "neighbor_label"):
          labels[other] = (await ResolverManager.get(blocks[other]).get_label())[:256]
    title = video_faithful.title_hint(
      self._block, (blocks[other] for other in title_ids if other in blocks), labels
    )
    neighbors = tuple(
      blocks[other]
      for other in subtitle_ids
      if other in blocks
      and (other not in derived_ids or blocks[other].resolver != "core.text.v1")
    )
    return neighbors, title, labels

  async def get_faithful_text(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
    include_transcript_with_subtitle: bool = False,
  ) -> VideoFaithfulText:
    """Read faithful video text.

    With materialization disabled, read only already-materialized text children.
    Refresh with materialization enabled appends changed text and tries ASR even with
    subtitles.
    """
    prepared = await self._materialize_faithful_text(
      refresh=refresh,
      materialize_missing=materialize_missing,
      include_transcript_with_subtitle=include_transcript_with_subtitle,
    )
    return VideoFaithfulText(
      **{
        role: text.strip() if text is not None else None
        for role, text in prepared.faithful_text.model_dump().items()
      }
    )

  async def get_faithful_text_channels(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
    include_transcript_with_subtitle: bool = False,
  ) -> VideoFaithfulTextIndex:
    """Return each persisted faithful text channel's role, Block ID, and char length."""
    prepared = await self._materialize_faithful_text(
      refresh=refresh,
      materialize_missing=materialize_missing,
      include_transcript_with_subtitle=include_transcript_with_subtitle,
    )
    return prepared.text_channels()

  async def prepare_for_interpretation(
    self, *, refresh: bool = False, include_keyframes: bool = False
  ) -> PreparedVideo:
    """Resolve text, media facts, and optional visual samples with one frame extraction."""
    return await self._materialize_faithful_text(
      refresh=refresh, include_media_facts=True, include_keyframes=include_keyframes
    )

  async def _materialize_faithful_text(  # noqa: PLR0913
    self,
    *,
    refresh: bool,
    materialize_missing: bool = True,
    include_transcript_with_subtitle: bool = False,
    include_media_facts: bool = False,
    include_keyframes: bool = False,
    solved: VideoSolvedContent | None = None,
  ) -> PreparedVideo:
    children = await self._read_faithful_children()
    text = {role: await self._child_text(role, child) for role, child in children.items()}

    def needs(role: VideoTextRole) -> bool:
      return refresh or not text.get(role)

    async def save(role: VideoTextRole, extracted: str) -> None:
      if cleaned := extracted.strip():
        existing_text = text.get(role)
        previous = (
          (children[role], existing_text.strip() if existing_text is not None else None)
          if role in children
          else None
        )
        retained = await materialize_text_child(
          self._block, role, cleaned, refresh=refresh, previous=previous
        )
        if retained is not None:
          children[role] = retained
          text[role] = await self._child_text(role, retained)

    def channel_blocks() -> dict[VideoTextRole, BlockID]:
      return {
        role: cast(BlockID, children[role].id) for role in _FAITHFUL_ROLES if text.get(role)
      }

    if not materialize_missing or not (
      include_media_facts or any(needs(role) for role in _FAITHFUL_ROLES)
    ):
      return PreparedVideo(VideoFaithfulText(**text), channel_blocks(), solved, None, ())

    title = None
    linked_subtitle = ""
    if needs("subtitle") or include_media_facts:
      neighbors, title, labels = await self._subtitle_context(
        include_subtitle_neighbors=needs("subtitle")
      )
      if needs("subtitle"):
        linked_subtitle = await video_faithful.linked_subtitles(
          self.block_id, neighbors, labels
        )
        await save("subtitle", linked_subtitle)

    value = await DeploymentConfigService.get(VIDEO_RESOLVER_CONFIG_KEY)
    config = value if isinstance(value, VideoResolverConfig) else VideoResolverConfig()

    def transcript_model() -> int | None:
      if needs("transcript") and (
        refresh or include_transcript_with_subtitle or not text.get("subtitle")
      ):
        return config.transcript_model
      return None

    ocr_model = config.text_model if needs("text") else None
    if ocr_model is not None and not await video_faithful.can_recognize_text(
      self.block_id, ocr_model
    ):
      ocr_model = None

    needs_media_subtitle = needs("subtitle") and not linked_subtitle
    if solved is None and (
      include_media_facts
      or needs_media_subtitle
      or transcript_model() is not None
      or ocr_model is not None
    ):
      with video_faithful.channel_attempt(self.block_id, "video_inspection"):
        solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)

    frames = ()
    if solved is not None:
      if needs_media_subtitle:
        await save(
          "subtitle",
          await video_faithful.media_subtitles(
            self.block_id, solved, config.subtitle_lookup, title
          ),
        )
      if solved.has_audio and (model := transcript_model()) is not None:
        await save(
          "transcript", await video_faithful.transcribe(self.block_id, solved, model)
        )
      if include_keyframes or ocr_model is not None:
        frames = await video_faithful.keyframes(self.block_id, solved)
      if ocr_model is not None and frames:
        await save(
          "text", await video_faithful.recognize_text(self.block_id, frames, ocr_model)
        )

    return PreparedVideo(
      VideoFaithfulText(**text),
      channel_blocks(),
      solved,
      title,
      video_faithful.select_visual_frames(frames) if include_keyframes else (),
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    if context == "default":
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    if materialize_missing:
      await self._materialize_faithful_text(refresh=refresh, solved=solved)
    return format_lexical_facts(
      "video",
      (
        ("media type", solved.detected_media_type),
        ("container", solved.container),
        ("codec", solved.video_codec),
        ("duration ms", solved.duration_ms),
        ("width", solved.width),
        ("height", solved.height),
        ("frame rate", solved.frame_rate),
        ("subtitle cues", len(solved.subtitles) or None),
      ),
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "video"
