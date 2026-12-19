from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import project_json
from inkcre_core.schemas.ai import JSONValue

from . import run_retrieval_program
from .contracts import RetrievalProgramRequest

RUN_RETRIEVAL_PROGRAM_TOOL = "run_retrieval_program"


@AgentManager.tool(
  RUN_RETRIEVAL_PROGRAM_TOOL,
  description=(
    "Run a read-only v1 retrieval program. Use earlier step IDs to compose seed, "
    "feature, propagate, expand, fuse and filter. Preserve returned reasons as evidence."
  ),
)
async def run_program(input: RetrievalProgramRequest) -> JSONValue:
  result = await run_retrieval_program(input.program)
  return project_json(result.model_dump(mode="json", exclude_none=True, by_alias=True))
