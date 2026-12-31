import fastapi

from inkcre_core.business.agent.main import AgentManager
from inkcre_core.business.agent.contracts import AgentNotFoundError, MissingAgentToolError
from inkcre_core.schemas.agent import AgentDefinitionModel, AgentForm, AgentUpdateForm
from inkcre_core.schemas.ai import FunctionTool

from .validation import (
  PageLimit,
  database_write,
  deleted,
  found,
  http_error,
  page,
  request_input,
)


ROUTER = fastapi.APIRouter(tags=["agent"])


@ROUTER.get("/agents")
async def list_agents(
  limit: PageLimit = None, cursor: int | None = None
) -> dict[str, object]:
  return page("agents", await AgentManager.list_definitions(limit=limit, cursor=cursor))


@ROUTER.get("/agents/{agent_id}")
async def get_agent(agent_id: int) -> AgentDefinitionModel:
  return found(await AgentManager.get_definition(agent_id), f"Agent {agent_id} not found")


@ROUTER.post("/agents", status_code=201)
async def create_agent(
  body: AgentForm, request: fastapi.Request, response: fastapi.Response
) -> AgentDefinitionModel:
  with database_write():
    result = await AgentManager.create_definition(body)
  response.headers["Location"] = str(request.url_for("get_agent", agent_id=result.id))
  return result


@ROUTER.patch("/agents/{agent_id}")
async def update_agent(agent_id: int, body: AgentUpdateForm) -> AgentDefinitionModel:
  with http_error(404, AgentNotFoundError), database_write(), request_input():
    return await AgentManager.update_definition(agent_id, body)


@ROUTER.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: int) -> None:
  deleted(await AgentManager.delete_definition(agent_id), f"Agent {agent_id} not found")


@ROUTER.get("/agent-tools")
def list_agent_tools(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page("tools", AgentManager.list_tools(limit=limit, cursor=cursor))


@ROUTER.get("/agent-tools/{tool_id}")
def get_agent_tool(tool_id: str) -> FunctionTool:
  with http_error(404, MissingAgentToolError):
    return AgentManager.get_tool(tool_id)
