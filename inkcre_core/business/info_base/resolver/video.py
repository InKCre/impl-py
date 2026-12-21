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
from inkcre_core.schemas.ai import JSONValue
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
from .materialization import materialize_text_child
from .subtitle_lookup import OpenSubtitlesLookupConfig
from .video_faithful import (
  VideoChannelCoverage,
  VideoChannelRelation,
  VideoChannelSource,
  VideoTextRole,
  parse_video_channel_relation,
)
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


class VideoTextChannel(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  role: VideoTextRole
  block_id: BlockID
  total_chars: int
  source: VideoChannelSource
  complete: bool = True
  coverage: VideoChannelCoverage | None = None
  provenance: dict[str, JSONValue] | None = None


class VideoFaithfulTextIndex(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  channels: tuple[VideoTextChannel, ...]


VideoOCRStatus = Literal[
  "extracted", "partial", "no_visible_text", "unconfigured", "failed", "reused"
]


@dataclass(frozen=True, slots=True)
class PreparedVideo:
  faithful_text: VideoFaithfulText
  channels: tuple[VideoTextChannel, ...]
  solved: VideoSolvedContent | None
  title_hint: str | None
  keyframes: tuple[VideoKeyframe, ...]
  sampled_keyframe_count: int = 0
  ocr_status: VideoOCRStatus | None = None

  def text_channels(self) -> VideoFaithfulTextIndex:
    return VideoFaithfulTextIndex(channels=self.channels)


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

  async def _read_faithful_children(
    self, *, refresh: bool = False
  ) -> tuple[
    dict[VideoTextRole, tuple[tuple[VideoChannelRelation, BlockModel], ...]],
    tuple[BlockModel, ...],
  ]:
    children: dict[VideoTextRole, tuple[tuple[VideoChannelRelation, BlockModel], ...]] = {}
    files: list[tuple[int, BlockModel]] = []
    active_files: dict[BlockID, BlockModel] = {}
    normalized_sources: set[BlockID] = set()
    async with graph_uow() as uow:
      for role in video_faithful.ROLE_SOURCES:
        outgoing = await uow.relations.get_outgoing_blocks(
          (self.block_id,), role, include_prefixed=True
        )
        if role == "subtitle":
          for edge, child in outgoing:
            if (
              child.resolver != "core.text.v1"
              and edge.content == "subtitle"
              and child.id is not None
              and child.id != self.block_id
            ):
              files.append((edge.id or 0, child))
              active_files[child.id] = child
        candidates = []
        for edge, child in outgoing:
          if child.resolver != "core.text.v1":
            continue
          if relation := parse_video_channel_relation(edge.content):
            if relation.source == "linked_subtitle" and relation.provenance is not None:
              source_id = cast(BlockID, relation.provenance["source_block_id"])
              active_source = active_files.get(source_id)
              if active_source is None:
                continue
              recorded_version = relation.provenance.get("source_updated_at")
              current_version = video_faithful.source_version(active_source)
              if recorded_version != current_version:
                continue
              normalized_sources.add(source_id)
            candidates.append((edge.id or 0, relation, child))
        if candidates:
          candidates.sort(key=lambda item: (item[1].preferred, item[0]), reverse=True)
          children[role] = tuple((relation, child) for _, relation, child in candidates)
    return children, tuple(
      child
      for _, child in sorted(files, key=lambda item: item[0])
      if refresh or child.id not in normalized_sources
    )

  async def _child_text(self, role: str, child: BlockModel) -> str | None:
    if child.storage is None:
      return child.content if child.content.strip() else None
    with video_faithful.channel_attempt(self.block_id, role):
      text = await ResolverManager.get(child).get_text(materialize_missing=False)
      return text if text and text.strip() else None
    return None

  async def _title_hint(self) -> str | None:
    if hint := video_faithful.title_hint(self._block):
      return hint
    cursor = None
    while True:
      async with graph_uow() as uow:
        outgoing = await uow.relations.get_endpoint_page(
          (self.block_id,), endpoint="from", limit=_RELATION_LIMIT, cursor=cursor
        )
        title_ids = tuple(
          edge.to_block_id
          for edge in outgoing
          if edge.to_block_id != self.block_id
          and edge.content.casefold() in {"title", "filename", "file name"}
        )
        titles = {item.id: item for item in await uow.blocks.get_many(title_ids)}
      for title_id in title_ids:
        if title_id in titles and (
          hint := await video_faithful.linked_title_hint(self.block_id, titles[title_id])
        ):
          return hint
      if len(outgoing) < _RELATION_LIMIT:
        return None
      cursor = outgoing[-1].id
      assert cursor is not None

  async def _prepare_channels(
    self,
    candidates_by_role: dict[
      VideoTextRole, tuple[tuple[VideoChannelRelation, BlockModel], ...]
    ],
  ) -> tuple[
    dict[VideoTextRole, tuple[VideoChannelRelation, BlockModel]],
    dict[VideoTextRole, str],
    tuple[VideoTextChannel, ...],
  ]:
    selected: dict[VideoTextRole, tuple[VideoChannelRelation, BlockModel]] = {}
    channels = []
    text = {}
    for role, candidates in candidates_by_role.items():
      for relation, child in candidates:
        if value := await self._child_text(role, child):
          selected[role] = relation, child
          text[role] = value
          channels.append(
            VideoTextChannel(
              role=role,
              block_id=cast(BlockID, child.id),
              total_chars=len(value),
              source=relation.source,
              complete=relation.complete,
              coverage=relation.coverage,
              provenance=relation.provenance,
            )
          )
          break
    return selected, text, tuple(channels)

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
    candidates_by_role, subtitle_files = await self._read_faithful_children(refresh=refresh)
    children, text, channels = await self._prepare_channels(candidates_by_role)

    def needs(role: VideoTextRole) -> bool:
      return refresh or role not in text or not children[role][0].complete

    confirmed_subtitle = "subtitle" in text and children["subtitle"][0].preferred
    if not materialize_missing or not (
      include_media_facts
      or subtitle_files
      or any(needs(role) for role in video_faithful.ROLE_SOURCES)
    ):
      return PreparedVideo(VideoFaithfulText(**text), channels, solved, None, ())

    saved = False

    async def save(
      role: VideoTextRole,
      extracted: str,
      relation_content: str,
      *,
      relation_prefix: str | None = None,
    ) -> bool:
      nonlocal saved
      if not (cleaned := extracted.strip()):
        return False
      previous = (children[role][1], text[role].strip()) if role in text else None
      retained = await materialize_text_child(
        self._block,
        role,
        cleaned,
        refresh=refresh or relation_prefix is not None,
        relation_content=relation_content,
        relation_prefix=relation_prefix,
        relation_filter=lambda content: parse_video_channel_relation(content) is not None,
        previous=previous,
      )
      saved |= retained is not None
      return retained is not None

    async def save_extraction(
      role: Literal["transcript", "text"], outcome: video_faithful.ExtractionOutcome
    ) -> None:
      await save(
        role,
        outcome.text,
        outcome.relation_content(role),
        relation_prefix=f"{role}:partial:v1" if outcome.failed_units else None,
      )

    linked = False
    for subtitle_file in subtitle_files:
      if extracted := await video_faithful.linked_subtitle(
        self.block_id, subtitle_file, refresh=refresh
      ):
        relation = video_faithful.video_channel_relation(
          "subtitle:linked:v1",
          {
            "source_block_id": subtitle_file.id,
            "source_updated_at": video_faithful.source_version(subtitle_file),
          },
        )
        if await save(
          "subtitle", extracted, relation, relation_prefix="subtitle:linked:v1"
        ):
          linked = confirmed_subtitle = True

    needs_media_subtitle = needs("subtitle") and not linked
    title = (
      await self._title_hint() if needs_media_subtitle or include_media_facts else None
    )
    value = await DeploymentConfigService.get(VIDEO_RESOLVER_CONFIG_KEY)
    config = value if isinstance(value, VideoResolverConfig) else VideoResolverConfig()

    def transcript_model() -> int | None:
      if needs("transcript") and (
        refresh or include_transcript_with_subtitle or not confirmed_subtitle
      ):
        return config.transcript_model
      return None

    ocr_status: VideoOCRStatus | None = None
    ocr_model = config.text_model if needs("text") else None
    if not needs("text"):
      ocr_status = "reused"
    elif ocr_model is None or not await video_faithful.can_recognize_text(
      self.block_id, ocr_model
    ):
      ocr_model = None
      ocr_status = "unconfigured"

    if solved is None and (
      include_media_facts
      or needs_media_subtitle
      or transcript_model() is not None
      or ocr_model is not None
    ):
      with video_faithful.channel_attempt(self.block_id, "video_inspection"):
        solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)

    frames: tuple[VideoKeyframe, ...] = ()
    if solved is None:
      if ocr_model is not None:
        ocr_status = "failed"
    else:
      if needs_media_subtitle and (
        subtitle := await video_faithful.media_subtitles(
          self.block_id,
          solved,
          None if confirmed_subtitle else config.subtitle_lookup,
          title,
        )
      ):
        extracted, relation = subtitle
        prefix = "subtitle:external:v1" if relation != "subtitle" else None
        if await save("subtitle", extracted, relation, relation_prefix=prefix):
          confirmed_subtitle |= relation == "subtitle"
      if solved.has_audio and (model := transcript_model()) is not None:
        await save_extraction(
          "transcript", await video_faithful.transcribe(self.block_id, solved, model)
        )
      keyframes_failed = False
      if include_keyframes or ocr_model is not None:
        extracted_frames = await video_faithful.keyframes(self.block_id, solved)
        if extracted_frames is None:
          keyframes_failed = True
          frames = ()
        else:
          frames = extracted_frames
      if ocr_model is not None and frames:
        outcome = await video_faithful.recognize_text(self.block_id, frames, ocr_model)
        await save_extraction("text", outcome)
        if outcome.text.strip():
          ocr_status = "partial" if outcome.failed_units else "extracted"
        elif outcome.failed_units:
          ocr_status = "failed"
        else:
          ocr_status = "no_visible_text"
      elif ocr_model is not None:
        ocr_status = "failed" if keyframes_failed else "no_visible_text"

    if saved:
      candidates_by_role, _ = await self._read_faithful_children()
      _, text, channels = await self._prepare_channels(candidates_by_role)
    return PreparedVideo(
      VideoFaithfulText(**text),
      channels,
      solved,
      title,
      video_faithful.select_visual_frames(frames) if include_keyframes else (),
      sampled_keyframe_count=len(frames),
      ocr_status=ocr_status,
    )

  async def materialize_lexical_children(self, *, refresh: bool = False) -> None:
    await self._materialize_faithful_text(refresh=refresh)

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
