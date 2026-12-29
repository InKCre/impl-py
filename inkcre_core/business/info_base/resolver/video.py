from dataclasses import dataclass
from typing import Literal, NamedTuple, cast

from av.video.stream import VideoStream
import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.configuration import PERSIST_CONFIG_SECRETS
from inkcre_core.persistence.info_base.uow import graph_read_uow
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.info_base import BlockForm, BlockID, BlockModel, row_id
from inkcre_core.schemas.info_base.main import StarsGraphForm

from . import video_faithful
from .audio import _container_name, _duration_ms, inspect_stream
from .contracts import (
  TextProjectionContext,
  UnsupportedResolverCapability,
)
from .inspection import (
  ByteContentFacts,
  detect_media_type,
  inspect_bytes,
)
from .main import Resolver, ResolverManager
from .materialization import materialize_text_child
from .video_faithful import (
  ChannelRevision,
  VideoChannelCoverage,
  VideoChannelRelation,
  VideoChannelSource,
  VideoTextRole,
  parse_video_channel_relation,
)
from .video_media import (
  SubtitleCue,
  extract_embedded_subtitle_cues,
  format_timestamped_subtitles,
  VideoKeyframe,
)


VIDEO_RESOLVER_CONFIG_KEY = "core.resolver.video"
VIDEO_RESOLVER_CONFIG_SCHEMA = "core.resolver.video.config.v1"


class _LegacySubtitleLookup(pydantic.BaseModel):
  """Round-trip existing v1 settings for Peers still running the earlier resolver."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

  api_key: pydantic.SecretStr
  username: str | None = None
  password: pydantic.SecretStr | None = None
  base_url: str = "https://api.opensubtitles.com/api/v1"
  user_agent: str = "InKCre v0.15.0"
  languages: tuple[str, ...] = ("zh-cn", "zh-tw", "en")

  @pydantic.field_serializer("api_key", "password", when_used="json")
  def serialize_credential(
    self, value: pydantic.SecretStr | None, info: pydantic.FieldSerializationInfo
  ) -> str | None:
    if value is None:
      return None
    if info.context and info.context.get(PERSIST_CONFIG_SECRETS):
      return value.get_secret_value()
    return str(value)


class VideoResolverConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

  text_model: int | None = None
  transcript_model: int | None = None
  subtitle_lookup: _LegacySubtitleLookup | None = pydantic.Field(
    default=None,
    description="Only used by older Peers. This resolver never queries subtitle services.",
  )


_CONFIG = DeploymentConfig(
  VIDEO_RESOLVER_CONFIG_KEY,
  VIDEO_RESOLVER_CONFIG_SCHEMA,
  VideoResolverConfig,
  ignore_mismatch=True,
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


class VideoTextChannel(pydantic.BaseModel, extra="forbid", frozen=True):
  role: VideoTextRole
  block_id: BlockID
  total_chars: int
  source: VideoChannelSource
  complete: bool = True
  coverage: VideoChannelCoverage | None = None
  provenance: dict[str, JSONValue] | None = None


class VideoFaithfulTextIndex(pydantic.BaseModel, extra="forbid", frozen=True):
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


class _Channel(NamedTuple):
  relation: VideoChannelRelation
  child: BlockModel
  text: str

  def describe(self) -> VideoTextChannel:
    return VideoTextChannel(
      role=self.relation.role,
      block_id=row_id(self.child),
      total_chars=len(self.text),
      source=self.relation.source,
      complete=self.relation.complete,
      coverage=self.relation.coverage,
      provenance=self.relation.provenance,
    )


_TITLE_PAGE_SIZE = 20
# Python casefold also accepts the single "fi" ligature in these field names.
_TITLE_FIELDS = ("title", "filename", "file name", "\ufb01lename", "\ufb01le name")


def _inspect_video(content: bytes) -> VideoSolvedContent:
  with inspect_stream(content, VideoStream) as (container, stream):
    codec = stream.codec_context
    subtitle_cues = extract_embedded_subtitle_cues(container)
    return VideoSolvedContent(
      content=content,
      byte_size=len(content),
      detected_media_type=detect_media_type(content),
      container=_container_name(container.format.name),
      video_codec=codec.name,
      duration_ms=_duration_ms(container, stream),
      width=codec.width,
      height=codec.height,
      frame_rate=float(rate) if (rate := stream.average_rate) is not None else None,
      subtitles=tuple(cue.text for cue in subtitle_cues),
      subtitle_cues=subtitle_cues,
      has_audio=bool(container.streams.audio),
    )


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
  ) -> tuple[dict[VideoTextRole, _Channel], tuple[BlockModel, ...]]:
    async with graph_read_uow() as uow:
      outgoing = await uow.relations.get_outgoing_blocks(
        (self.block_id,), *video_faithful.ROLE_SOURCES, include_prefixed=True
      )

    # Linked text is current only while its original attachment and version match.
    files = [
      (edge.id or 0, child)
      for edge, child in outgoing
      if edge.content == "subtitle"
      and child.resolver != "core.text.v1"
      and child.id not in (None, self.block_id)
    ]
    active = {child.id: video_faithful.source_version(child) for _, child in files}
    normalized: set[BlockID] = set()
    candidates: dict[VideoTextRole, list[tuple[int, VideoChannelRelation, BlockModel]]] = {
      role: [] for role in video_faithful.ROLE_SOURCES
    }
    for edge, child in outgoing:
      if child.resolver != "core.text.v1":
        continue
      if relation := parse_video_channel_relation(edge.content):
        if relation.source == "linked_subtitle" and relation.provenance is not None:
          source = cast(BlockID, relation.provenance["source_block_id"])
          if source not in active or active[source] != relation.provenance.get(
            "source_updated_at"
          ):
            continue
          normalized.add(source)
        candidates[relation.role].append((edge.id or 0, relation, child))

    # Hydration may read remote storage. Finish the graph transaction first.
    children: dict[VideoTextRole, _Channel] = {}
    for role, choices in candidates.items():
      choices.sort(key=lambda item: (item[1].preferred, item[0]), reverse=True)
      for _, relation, child in choices:
        if value := await self._child_text(role, child):
          children[role] = _Channel(relation, child, value)
          break
    return children, tuple(
      child
      for _, child in sorted(files, key=lambda item: item[0])
      if refresh or child.id not in normalized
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
      async with graph_read_uow() as uow:
        titles = await uow.relations.named_targets(
          self.block_id, _TITLE_FIELDS, cursor=cursor, limit=_TITLE_PAGE_SIZE
        )
      for _, title in titles:
        if hint := await video_faithful.linked_title_hint(self.block_id, title):
          return hint
      if len(titles) < _TITLE_PAGE_SIZE:
        return None
      cursor = row_id(titles[-1][0])

  async def get_faithful_text(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = False,
    include_transcript_with_subtitle: bool = False,
  ) -> VideoFaithfulText:
    """Read faithful video text.

    Read saved text by default. Enable materialization to extract missing text.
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
    materialize_missing: bool = False,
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
    children, subtitle_files = await self._read_faithful_children(refresh=refresh)
    title = None
    frames: tuple[VideoKeyframe, ...] | None = None
    ocr_status: VideoOCRStatus | None = None

    def prepared() -> PreparedVideo:
      samples = frames or ()
      return PreparedVideo(
        VideoFaithfulText(**{role: c.text for role, c in children.items()}),
        tuple(c.describe() for c in children.values()),
        solved,
        title,
        video_faithful.select_visual_frames(samples) if include_keyframes else (),
        sampled_keyframe_count=len(samples),
        ocr_status=ocr_status,
      )

    def needs(role: VideoTextRole) -> bool:
      return refresh or role not in children or not children[role].relation.complete

    if not materialize_missing or not (
      include_media_facts
      or subtitle_files
      or any(needs(role) for role in video_faithful.ROLE_SOURCES)
    ):
      return prepared()

    saved = False

    async def save(
      role: VideoTextRole, extracted: str, revision: ChannelRevision | None
    ) -> bool:
      nonlocal saved
      if not (cleaned := extracted.strip()):
        return False
      prior = children.get(role)
      prefix, content = revision.encode(role) if revision else (None, role)
      retained = await materialize_text_child(
        self._block,
        content,
        cleaned,
        refresh=refresh or revision is not None,
        revision_prefix=prefix,
        valid_revision=lambda value: parse_video_channel_relation(value) is not None,
        previous=(prior.child, prior.text.strip()) if prior else None,
      )
      saved |= retained
      return retained

    linked = False
    for subtitle_file in subtitle_files:
      if extracted := await video_faithful.linked_subtitle(
        self.block_id, subtitle_file, refresh=refresh
      ):
        linked |= await save(
          "subtitle",
          extracted,
          ChannelRevision(
            "linked",
            {
              "source_block_id": subtitle_file.id,
              "source_updated_at": video_faithful.source_version(subtitle_file),
            },
          ),
        )

    confirmed_subtitle = linked or (
      "subtitle" in children and children["subtitle"].relation.preferred
    )
    needs_media_subtitle = needs("subtitle") and not linked
    title = await self._title_hint() if include_media_facts else None
    config = await _CONFIG.get() or VideoResolverConfig()

    def transcript_model() -> int | None:
      if needs("transcript") and (
        refresh or include_transcript_with_subtitle or not confirmed_subtitle
      ):
        return config.transcript_model
      return None

    ocr_model = None
    if not needs("text"):
      ocr_status = "reused"
    elif config.text_model is not None and await video_faithful.can_recognize_text(
      self.block_id, config.text_model
    ):
      ocr_model = config.text_model
      ocr_status = "failed"  # Until inspection and frame extraction both succeed.
    else:
      ocr_status = "unconfigured"

    if solved is None and (
      include_media_facts
      or needs_media_subtitle
      or transcript_model() is not None
      or ocr_model is not None
    ):
      with video_faithful.channel_attempt(self.block_id, "video_inspection"):
        solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)

    if solved is not None:
      if needs_media_subtitle:
        if cues := format_timestamped_subtitles(solved.subtitle_cues):
          confirmed_subtitle |= await save("subtitle", cues, None)
      if solved.has_audio and (model := transcript_model()) is not None:
        transcript = await video_faithful.transcribe(self.block_id, solved, model)
        await save("transcript", transcript.text, transcript.revision)
      if include_keyframes or ocr_model is not None:
        frames = await video_faithful.keyframes(self.block_id, solved)
      if ocr_model is not None and frames is not None:
        outcome = await video_faithful.recognize_text(self.block_id, frames, ocr_model)
        if outcome.text:
          await save("text", outcome.text, outcome.revision)
          ocr_status = "partial" if outcome.failed_units else "extracted"
        elif not outcome.failed_units:
          ocr_status = "no_visible_text"

    if saved:
      children, _ = await self._read_faithful_children()
    return prepared()

  async def materialize_lexical_children(self, *, refresh: bool = False) -> None:
    await self._materialize_faithful_text(refresh=refresh)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = False,
  ) -> str:
    if context == "default":
      raise UnsupportedResolverCapability(self.__rsotype__, "text")
    solved = await self.get_solved_content(refresh=refresh, materialize_missing=False)
    if materialize_missing:
      await self._materialize_faithful_text(refresh=refresh, solved=solved)
    return solved.lexical_facts(
      "video",
      ("container", solved.container),
      ("codec", solved.video_codec),
      ("duration ms", solved.duration_ms),
      ("width", solved.width),
      ("height", solved.height),
      ("frame rate", solved.frame_rate),
      ("subtitle cues", len(solved.subtitles) or None),
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "video"
