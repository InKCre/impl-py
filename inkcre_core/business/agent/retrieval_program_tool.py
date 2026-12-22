from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import project_json
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.retrieval_program import (
  ProgramError,
  RetrievalProgramRequest,
  script_help,
)


@AgentManager.tool("run_retrieval_program", description=script_help)
async def run_program(input: RetrievalProgramRequest) -> JSONValue:
  from inkcre_core.business.retrieval_program import run_retrieval_program

  try:
    result = await run_retrieval_program(input)
  except ProgramError as error:
    return project_json(error.diagnostic.model_dump(exclude_none=True))
  return project_json(result.model_dump(mode="json", by_alias=True))
