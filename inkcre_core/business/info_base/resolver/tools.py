from copy import deepcopy
from functools import lru_cache
import typing

import pydantic

from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import project_json
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE
from inkcre_core.schemas.info_base.block import BlockID, BlockModel, ResolverType
from inkcre_core.libs.obsrv.telemetry import emit_event

from .main import ResolverManager, ResolverMethodContract


RESOLVER_TOOL = "resolver"


class ResolverMethodCall(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block_id: BlockID
  method: str
  arguments: dict[str, JSONValue] = pydantic.Field(default_factory=dict)


class ResolverDescribeInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["describe"]
  resolver_types: tuple[ResolverType, ...] = ()
  block_ids: tuple[BlockID, ...] = ()
  calls: tuple[ResolverMethodCall, ...] = pydantic.Field(default=(), max_length=0)


class ResolverInvokeInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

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


def _resolver_input_model() -> type[pydantic.BaseModel]:
  common = ResolverManager.get_common_method_contracts()
  names = {item.name for item in common}
  methods = tuple(
    method
    for key in tuple(ResolverManager.RESOLVER_CLS)
    for method in ResolverManager.get_method_contracts(key)
    if method.name in names
  )
  return _bound_input(common, methods)


@lru_cache(maxsize=1)
def _bound_input(
  common: tuple[ResolverMethodContract, ...], methods: tuple[ResolverMethodContract, ...]
) -> type[ResolverMetaToolInput]:
  variants: list[type[pydantic.BaseModel]] = []
  seen: set[tuple[str, tuple[tuple[str, str, str, str], ...]]] = set()
  for contract in common + methods:
    signature = (
      contract.name,
      tuple(
        (name, repr(field.annotation), repr(field.default), repr(field.metadata))
        for name, field in contract.input_model.model_fields.items()
      ),
    )
    if signature in seen:
      continue
    seen.add(signature)
    variants.append(
      pydantic.create_model(
        f"{contract.name}_Call_{len(variants)}",
        __config__=pydantic.ConfigDict(extra="forbid"),
        block_id=(int, ...),
        method=(
          typing.cast(typing.Any, typing.Literal)[contract.name],
          pydantic.Field(description=contract.description),
        ),
        arguments=(
          contract.input_model,
          ...
          if any(
            field.is_required() for field in contract.input_model.model_fields.values()
          )
          else pydantic.Field(default_factory=contract.input_model),
        ),
      )
    )

  variants.append(
    pydantic.create_model(
      "ExtraMethodCall",
      __base__=ResolverMethodCall,
      method=(
        str,
        pydantic.Field(
          json_schema_extra={"not": {"enum": [contract.name for contract in common]}}
        ),
      ),
    )
  )
  call_type = typing.cast(typing.Any, typing.Union)[tuple(variants)]
  invoke = pydantic.create_model(
    "BoundResolverInvokeInput",
    __base__=ResolverInvokeInput,
    calls=(
      tuple[call_type, ...],
      pydantic.Field(min_length=1, max_length=SEARCH_PAGE_SIZE),
    ),
  )
  provider_envelope = pydantic.create_model(
    "ResolverEnvelope",
    __base__=ResolverDescribeInput,
    action=(typing.Literal["describe", "invoke"], ...),
    calls=(tuple[call_type, ...], pydantic.Field(default=(), max_length=SEARCH_PAGE_SIZE)),
  )
  method_contract = pydantic.RootModel[
    typing.Annotated[ResolverDescribeInput | invoke, pydantic.Field(discriminator="action")]
  ]

  def schema(*args, **kwargs) -> dict[str, JSONValue]:
    result = method_contract.model_json_schema(*args, **kwargs)
    envelope = provider_envelope.model_json_schema(*args, **kwargs)
    result.update(type="object", properties=envelope["properties"])
    result.setdefault("$defs", {}).update(envelope.get("$defs", {}))
    return result

  default_schema = schema()

  class BoundResolverInput(ResolverMetaToolInput):
    @classmethod
    def model_json_schema(cls, *args, **kwargs) -> dict[str, JSONValue]:
      return schema(*args, **kwargs) if args or kwargs else deepcopy(default_schema)

  return BoundResolverInput


async def _invoke(
  call: ResolverMethodCall, block: BlockModel | None
) -> dict[str, JSONValue]:
  if block is None:
    return {"error": "not_found"}
  if block.resolver not in ResolverManager.RESOLVER_CLS:
    return {
      "error": "resolver_unavailable",
      "message": f"Resolver {block.resolver!r} is not registered.",
    }
  contract = ResolverManager.get_method_contract(block.resolver, call.method)
  if contract is None:
    return {
      "error": "method_unavailable",
      "message": "Method does not exist; use describe for available method contracts.",
      "available_methods": [
        item.name for item in ResolverManager.get_method_contracts(block.resolver)
      ],
    }
  try:
    # Repeated calls share one read, never a mutable Block or its hydration cache.
    value = await ResolverManager.invoke_method(
      BlockModel.model_validate(block), call.method, call.arguments
    )
    projected = project_json(value)
  except pydantic.ValidationError as error:
    return {
      "error": "invalid_arguments",
      "fields": typing.cast(
        JSONValue,
        error.errors(include_url=False, include_context=False, include_input=False),
      ),
      "input_schema": contract.input_schema,
    }
  except Exception as error:
    return {"error": type(error).__name__, "message": str(error)}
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
  input_model_factory=_resolver_input_model,
  description="Describe or invoke public typed read methods on exact Block Resolvers.",
)
async def resolver(input: ResolverMetaToolInput) -> JSONValue:
  request = input.root
  if request.action == "describe":
    found = await BlockService.get_many(request.block_ids)
    registered = ResolverManager.RESOLVER_CLS.keys()
    ids = set(request.resolver_types) | {block.resolver for block in found}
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
        "missing_blocks": sorted(set(request.block_ids) - {block.id for block in found}),
        "missing_resolvers": sorted(ids - registered),
      },
    )

  found = await BlockService.get_many({call.block_id for call in request.calls})
  blocks = {block.id: block for block in found}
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
