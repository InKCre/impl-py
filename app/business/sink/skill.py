import hashlib
import typing

from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp_types import RequestParams

from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE


SKILL_URI = "skill://inkcre/use-inkcre/SKILL.md"
SKILL_FRONTMATTER = {
  "name": "use-inkcre",
  "description": (
    "Use InKCre when information the human collected earlier could improve the "
    "quality or efficiency of the current productive or creative work."
  ),
}
SKILL_CONTENT = f"""---
name: {SKILL_FRONTMATTER["name"]}
description: {SKILL_FRONTMATTER["description"]}
---

# 使用 InKCre

当用户此前收集的决策、偏好或示例能帮助当前任务时，查找这些资料。用 Block 和有方向的 Relation
支撑结论，记录来源，并区分观察和推论。

- **特征检索**：用 `query` 的 `features` 选择词法、语义或感知特征，可以组合。
  保存命中实体、融合分数和各特征理由。搜索指定 Source 时可用其外部读取方法，或在词法查询中
  提供 `source_scopes`。每页最多 {SEARCH_PAGE_SIZE} 条。保持查询、特征和筛选条件，传回
  本地的 next_cursor 到 cursor，省略不必重复读取的来源。要看某个目标的全部匹配，单开一次
  仅词法、无筛选的同词查询，将目标 Block ID 传给 evidence_for，再逐页读取。
  逐个检查 `source_results` 的 error、coverage 和 scope，保留 Source locator。
  设置 include_info_base=false 单独续查来源，保留原词、Block 和选项，将各自的 next_cursor
  放入对应的 source_scopes[].cursor。空页也可能有下一页。读完仍应注明 partial 的范围。
  空结果时查看当前筛选范围内的总数、缺失数和
  过期数。个别块缺索引不代表检索不可用。先用精确的 Resolver 筛选和较短的关键词重试。
  如需浏览名称，省略 query 和 features，按 filters 设置 labels_only=true 和 limit=100，
  沿 next_cursor 翻页。仅对缺少标签或需要完整内容的候选单独读取。
  要选取单个原始块，如路径的起点和终点，用 lexical 和 target=block。
  媒体特征也用 query。reference 接受 block、image_base64 或 audio_base64，
  可附 region 或 at_ms。features 选择 exact、duplicate、shape、semantic、words 或 sound。
  纯文字找画面用 target=media 与 semantic。语义通道可能调用计费服务。
  查看 reasons 下的 evidence 和 errors。用 media_index_status 检查采样覆盖和拒绝位置。
  要追溯出处，保留命中的实体和位置，再沿图查询。
- **图检索**：用 `expand_entities` 查邻域。按实体引用将各自的 next_cursor 放入 cursors，
  保留方向和关系筛选。用 `find_path` 查路径，遇到 limit_reached 可增大 max_explored_blocks。
  需要从种子沿关系
  传递相关性时，在检索程序中用 `propagate`，并保留种子、经过的关系和路径贡献。
- **混合检索**通过检索程序组合特征和图查询。例如先按画面、字幕召回，再沿入边找出处，
  可写 features(["shape", "words"], block=42, query="海边").expand(direction="in")。
  用 `run_retrieval_program` 提交 Python 脚本，按工具帮助中的
  `retrieval.pyi` 编写。HTTP 的 `GET /retrieval/programs/help` 也提供同一份存根。
  脚本末尾写查询、命中列表或 JSON 值。后续轮次把同一个 `session` 连同新脚本一起传入。

保留每次提交的脚本、命中理由和诊断，用 `open_entities` 或 `read_blocks` 核对要引用的原文。
`kind=limit` 表示触发预算，`session_expired` 时应开启新会话。
`session_conflict` 表示并发轮次已更新会话，可以用同一个 ID 重试。
"""


class SkillsListParams(RequestParams):
  cursor: str | None = None


class SkillsGetParams(RequestParams):
  uri: str


def _skill_entry() -> dict[str, typing.Any]:
  digest = hashlib.sha256(SKILL_CONTENT.encode()).hexdigest()
  return {
    "uri": SKILL_URI,
    "frontmatter": SKILL_FRONTMATTER,
    "resources": [{"uri": SKILL_URI, "digest": f"sha256:{digest}"}],
  }


async def _list_skills(
  _context: ServerRequestContext[typing.Any, typing.Any],
  params: SkillsListParams,
) -> HandlerResult:
  if params.cursor is not None:
    return {"skills": []}
  return {"skills": [_skill_entry()]}


async def _get_skill(
  _context: ServerRequestContext[typing.Any, typing.Any],
  params: SkillsGetParams,
) -> HandlerResult:
  if params.uri != SKILL_URI:
    return {"skill": None}
  return {"skill": _skill_entry()}


class InkCreSkillsExtension(Extension):
  """OpenAI-supported static subset of the draft MCP Skills extension."""

  identifier = "io.modelcontextprotocol/skills"

  def methods(self) -> tuple[MethodBinding, ...]:
    return (
      MethodBinding("skills/list", SkillsListParams, _list_skills),
      MethodBinding("skills/get", SkillsGetParams, _get_skill),
    )
