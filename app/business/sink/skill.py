import hashlib
import typing

from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp_types import RequestParams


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

- **特征检索**：用 `query` 的 `features` 选择 `lexical`、`semantic` 或两者。
  保存命中实体、融合分数和各特征理由。搜索指定 Source 时可用其外部读取方法，或在词法查询中
  提供 `source_scopes`。保留 Source locator，查看空词法结果的索引覆盖信息。
- **图检索**：用 `expand_entities` 查邻域，用 `find_path` 查路径。需要从种子沿关系
  传递相关性时，在检索程序中用 `propagate`，并保留种子、经过的关系和路径贡献。
- **检索程序**：用 `run_retrieval_program` 组合 `seed`、`feature`、`propagate`、
  `expand`、`fuse`、`filter`。给步骤分配唯一 ID，在 `from` 或 `inputs` 中引用
  更早的步骤，并指定 `output`。例如先用词法和语义找种子，再传导，最后融合两路证据。

需要根据中间结果决定下一步时，逐次调用工具或提交下一段程序。保留每次实际提交的程序、
步骤状态、实体与命中理由，用 `open_entities` 或 `read_blocks` 核对要引用的原文。
`limit_reached` 表示搜索受预算截断，模型参与或临时编排的过程可能无法复现。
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
