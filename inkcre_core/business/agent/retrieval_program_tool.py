from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import project_json
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.retrieval_program import (
  SCRIPT_HELP,
  ProgramError,
  RetrievalProgramRequest,
)


@AgentManager.tool("run_retrieval_program", description=SCRIPT_HELP)
async def run_program(input: RetrievalProgramRequest) -> JSONValue:
  from inkcre_core.business.retrieval_program import run_retrieval_program

  try:
    result = await run_retrieval_program(input)
  except ProgramError as error:
    return project_json(error.diagnostic.model_dump(exclude_none=True))
  return project_json(result.model_dump(mode="json", by_alias=True))
