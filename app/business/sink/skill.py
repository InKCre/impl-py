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

# Use InKCre

Consult prior decisions, preferences or examples when they can improve the task,
even without an explicit search request. Skip unrelated lookups.

Use Blocks and directed Relations as evidence. Keep provenance and separate
observations from your own conclusions.

For a specific configured Source, use its discovered external read or include its
anchor in lexical search. Preserve the Source locator.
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
