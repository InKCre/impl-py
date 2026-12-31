import typing

import pydantic

from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import BINARY_RESULT_ERROR, project_json
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE
from inkcre_core.schemas.info_base.block import BlockID, BlockModel, ResolverType
from inkcre_core.libs.obsrv.telemetry import emit_event

from .contracts import ResolverMethodInputError, read_failure_message
from .main import ResolverManager


RESOLVER_TOOL = "resolver"


class ResolverMethodCall(pydantic.BaseModel, extra="forbid", frozen=True):
  block_id: BlockID
  method: str
  arguments: dict[str, JSONValue] = pydantic.Field(default_factory=dict)


class ResolverDescribeInput(pydantic.BaseModel, extra="forbid", frozen=True):
  action: typing.Literal["describe"]
  resolver_types: tuple[ResolverType, ...] = ()
  block_ids: tuple[BlockID, ...] = ()
  calls: tuple[ResolverMethodCall, ...] = pydantic.Field(default=(), max_length=0)


class ResolverInvokeInput(pydantic.BaseModel, extra="forbid", frozen=True):
  action: typing.Literal["invoke"]
  resolver_types: tuple[ResolverType, ...] = pydantic.Field(default=(), max_length=0)
  block_ids: tuple[BlockID, ...] = pydantic.Field(default=(), max_length=0)
  calls: tuple[ResolverMethodCall, ...] = pydantic.Field(
    min_length=1, max_length=SEARCH_PAGE_SIZE
  )


class ResolverMetaToolInput(
  pydantic.RootModel[
    typing.Annotated[
      ResolverDescribeInput | ResolverInvokeInput,
      pydantic.Field(discriminator="action"),
    ]
  ]
):
  pass


async def _invoke(
  call: ResolverMethodCall, block: BlockModel | None
) -> dict[str, JSONValue]:
  if block is None:
    return {"error": "not_found"}
  methods = ResolverManager.method_table(block.resolver)
  if methods is None:
    return {
      "error": "resolver_unavailable",
      "message": f"Resolver {block.resolver!r} is not registered.",
    }
  contract = methods.get(call.method)
  if contract is None:
    return {
      "error": "method_unavailable",
      "message": "Method does not exist; use describe for available method contracts.",
      "available_methods": list[JSONValue](methods),
    }
  try:
    if contract.returns_stored_bytes(block, call.arguments):
      raise TypeError(BINARY_RESULT_ERROR)
    value = await contract.invoke(block.copy_for_read(), call.arguments)
    projected = project_json(value)
  except ResolverMethodInputError as error:
    return {
      "error": "invalid_arguments",
      "fields": [
        {"type": code, "loc": list(path), "msg": message}
        for path, code, message in error.issues()
      ],
      "input_schema": contract.input_schema,
    }
  except Exception as error:
    return {"error": type(error).__name__, "message": read_failure_message(error)}
  emit_event(
    "inkcre.entity.read",
    {
      "inkcre.entity.read.kind": "resolved",
      "inkcre.entity.block_ids": (call.block_id,),
      "inkcre.entity.read.count": 1,
    },
  )
  return {"result": projected}


@AgentManager.tool(
  RESOLVER_TOOL,
  description=(
    "Read exact Blocks. For invoke, supply calls with block_id, method and "
    "optional arguments. Common methods include get_label, get_text, "
    "get_faithful_text for media, get_solved_content and get_relations. "
    "Use describe with block_ids or "
    "resolver_types for supported arguments. Setting materialize_missing=true "
    "can save content or charge for model use."
  ),
)
async def resolver(input: ResolverMetaToolInput) -> JSONValue:
  request = input.root
  if request.action == "describe":
    found = await BlockService.metadata(request.block_ids)
    registered = ResolverManager.RESOLVER_CLS.keys()
    ids = set(request.resolver_types) | {block.resolver for block in found.values()}
    if not request.block_ids and not request.resolver_types:
      ids.update(registered)
    return typing.cast(
      JSONValue,
      {
        "results": [
          {
            "resolver": resolver_id,
            "methods": [
              contract.describe()
              for contract in ResolverManager.get_method_contracts(resolver_id)
            ],
          }
          for resolver_id in sorted(ids & registered)
        ],
        "missing_blocks": sorted(set(request.block_ids).difference(found)),
        "missing_resolvers": sorted(ids - registered),
      },
    )

  blocks = await BlockService.get_many_indexed({call.block_id for call in request.calls})
  return {
    "results": [
      {
        "index": index,
        "block_id": call.block_id,
        "method": call.method,
        **await _invoke(call, blocks.get(call.block_id)),
      }
      for index, call in enumerate(request.calls)
    ]
  }
