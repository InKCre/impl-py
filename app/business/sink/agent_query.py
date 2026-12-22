from __future__ import annotations

import typing

import fastapi
import pydantic
from starlette.routing import BaseRoute

from inkcre_core.database_contract import jobs as contracts
from inkcre_core.database_contract.jobs import AgentQueryJobParameters
from inkcre_core.business.agent import AgentManager, ToolExecution
from inkcre_core.business.job import JobHandler, JobManager
from app.middleware import require_peer_jwt
from inkcre_core.persistence.job.uow import JobUnitOfWork
from inkcre_core.schemas.ai import (
  AssistantMessage,
  JSONValue,
  TextContentPart,
  UserMessage,
)
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.sink import SinkModel
from inkcre_core.libs.obsrv.telemetry import emit_event, record_safely

from .base import SinkBase
from .errors import SinkNotFoundError, SinkStateConflictError
from .main import SinkManager


AGENT_QUERY_SINK_TYPE = "core.agent-query.v1"
AGENT_QUERY_JOB_TYPE = contracts.AGENT_QUERY.id
SUBMIT_QUERY_RESULT_TOOL = "submit_query_result"


class AgentQueryConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  agent: int


class AgentQueryReference(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["block", "relation"]
  id: int


class AgentQueryResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  answer: str = pydantic.Field(min_length=1)
  references: tuple[AgentQueryReference, ...] = ()


class AgentQueryRequest(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  query: str = pydantic.Field(min_length=1)
  timeout_seconds: int | None = pydantic.Field(default=None, gt=0)


class AgentQueryResultMissingError(RuntimeError):
  """A normal Agent Turn ended without delivering its required result."""


@AgentManager.tool(
  SUBMIT_QUERY_RESULT_TOOL,
  description=(
    "Submit the answer to this information need and its supporting entities. "
    "Cite entities with returned reasons and report whether a retrieval budget was reached."
  ),
  truncate_output=False,
)
async def submit_query_result(input: AgentQueryResult) -> JSONValue:
  return typing.cast(JSONValue, input.model_dump(mode="json"))


class AgentQuerySink(
  SinkBase[AgentQueryConfig],
  sink_type=AGENT_QUERY_SINK_TYPE,
  config_cls=AgentQueryConfig,
):
  """Answer information needs by composing registered info-base read tools."""

  def __init__(self, model: SinkModel) -> None:
    super().__init__(model)
    self._app: fastapi.FastAPI | None = None
    self._routes: tuple[BaseRoute, ...] = ()

  async def on_start(self, app: fastapi.FastAPI) -> None:
    sink_id = typing.cast(int, self.model.id)
    router = fastapi.APIRouter(dependencies=[fastapi.Depends(require_peer_jwt)])

    @router.post(
      f"/sinks/{sink_id}/query",
      status_code=fastapi.status.HTTP_202_ACCEPTED,
      name=f"agent_query_{sink_id}",
    )
    async def create_query(
      body: AgentQueryRequest,
      request: fastapi.Request,
      response: fastapi.Response,
      background: fastapi.BackgroundTasks,
    ) -> JobModel:
      job = await JobManager.create(
        AGENT_QUERY_JOB_TYPE,
        {"sink": sink_id, "query": body.query},
        body.timeout_seconds,
      )
      response.headers["Location"] = str(request.url_for("get_job", job_id=job.id))
      background.add_task(JobManager.notify_worker)
      return job

    existing = {id(route) for route in app.router.routes}
    app.include_router(router)
    self._routes = tuple(route for route in app.router.routes if id(route) not in existing)
    app.openapi_schema = None
    self._app = app

  async def on_close(self) -> None:
    if self._app is not None and self._routes:
      owned = {id(route) for route in self._routes}
      self._app.router.routes[:] = [
        route for route in self._app.router.routes if id(route) not in owned
      ]
      self._app.openapi_schema = None
    self._routes = ()
    self._app = None

  async def can_execute(self) -> bool:
    return await AgentManager.can_execute(self.config.agent, "text")

  async def execute(self, job: JobModel, query: str) -> None:
    thread = await AgentManager.create_thread(self.config.agent)
    result: dict[str, JSONValue] | None = None

    def accept_result(_: AssistantMessage, executions: tuple[ToolExecution, ...]) -> None:
      nonlocal result
      for item in executions:
        if (
          item.call.tool == SUBMIT_QUERY_RESULT_TOOL
          and item.successful_input is not None
          and not item.result.is_error
        ):
          result = typing.cast(dict[str, JSONValue], item.result.content)

    try:
      termination = await thread.start_turn(
        UserMessage(content=(TextContentPart(text=query),)), on_step_committed=accept_result
      )
    finally:
      if result is not None:
        job.state = {**job.state, "result": result}
        record_safely(_record_result, job.id, str(thread.id), result)
    job.state = {**job.state, "termination": termination.value}
    if result is None:
      raise AgentQueryResultMissingError(
        "Agent Query completed without submit_query_result"
      )


def _record_result(
  job_id: int | None, thread_id: str, result: dict[str, JSONValue]
) -> None:
  references = typing.cast(list[dict[str, JSONValue]], result["references"])
  reported = [
    reference
    for reference in references[:128]
    if type(reference["id"]) is int and 0 < typing.cast(int, reference["id"]) < 2**63
  ]
  emit_event(
    "inkcre.agent.query.result",
    {
      "inkcre.job.id": job_id or 0,
      "gen_ai.conversation.id": thread_id,
      "inkcre.entity.block_ids": tuple(
        typing.cast(int, ref["id"]) for ref in reported if ref["type"] == "block"
      ),
      "inkcre.entity.relation_ids": tuple(
        typing.cast(int, ref["id"]) for ref in reported if ref["type"] == "relation"
      ),
      "inkcre.agent.reference_count": len(references),
      "inkcre.agent.unreported_reference_count": len(references) - len(reported),
    },
  )


class AgentQueryJobHandler(
  JobHandler[AgentQueryJobParameters], job_type=contracts.AGENT_QUERY
):
  @classmethod
  async def normalize_parameters(
    cls,
    parameters: dict[str, typing.Any],
    uow: JobUnitOfWork,
  ) -> dict[str, typing.Any]:
    normalized = await super().normalize_parameters(parameters, uow)
    sink = await SinkManager.get(normalized["sink"])
    if sink.type != AGENT_QUERY_SINK_TYPE:
      raise SinkStateConflictError(
        f"Sink {sink.id} is not an {AGENT_QUERY_SINK_TYPE} instance"
      )
    return normalized

  @classmethod
  async def can_handle(cls, parameters: AgentQueryJobParameters) -> bool:
    sink = SinkManager.get_running(parameters.sink)
    return isinstance(sink, AgentQuerySink) and await sink.can_execute()

  @classmethod
  async def handle(cls, job: JobModel, parameters: AgentQueryJobParameters) -> None:
    sink = SinkManager.get_running(parameters.sink)
    if not isinstance(sink, AgentQuerySink):
      raise SinkNotFoundError(f"Agent Query Sink {parameters.sink} is not running")
    await sink.execute(job, parameters.query)
