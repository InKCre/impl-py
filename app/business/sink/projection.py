from __future__ import annotations

import base64
import datetime
import enum
import json
import typing

import pydantic

from inkcre_core.business.agent.projection import projection_fields
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.schemas.info_base.block import BlockMetadata, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

from .contracts import ContentMode, ResolverMethodCall


INLINE_BUDGET = 64 * 1024
type Selector = tuple[str | int, ...]


class BlockRead(typing.NamedTuple):
  block: int
  mode: ContentMode


type Read = BlockRead | ResolverMethodCall


class Resource(typing.TypedDict):
  uri: str
  size: int
  mime_type: typing.NotRequired[str]


def block_preview(block: BlockMetadata | BlockModel) -> dict[str, pydantic.JsonValue]:
  return {
    "id": block.id,
    "resolver": block.resolver,
    "storage": block.storage,
    "created_at": block.created_at.isoformat() if block.created_at is not None else None,
    "updated_at": block.updated_at.isoformat() if block.updated_at is not None else None,
  }


def relation_preview(relation: RelationModel) -> dict[str, pydantic.JsonValue]:
  return {
    "id": relation.id,
    "from_block_id": relation.from_block_id,
    "to_block_id": relation.to_block_id,
    "content": relation.content,
    "updated_at": relation.updated_at.isoformat()
    if relation.updated_at is not None
    else None,
  }


def encode_selector(path: Selector) -> str:
  if not path:
    return "root"
  return base64.urlsafe_b64encode(json.dumps(path).encode()).decode().rstrip("=")


def encode_json(value: object) -> str:
  return (
    base64.urlsafe_b64encode(
      json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    )
    .decode()
    .rstrip("=")
  )


def decode_json(value: str) -> object:
  padding = "=" * (-len(value) % 4)
  return json.loads(base64.urlsafe_b64decode(value + padding))


def decode_selector(selector: str) -> Selector:
  if selector == "root":
    return ()
  value = decode_json(selector)
  if not isinstance(value, list) or any(not isinstance(item, str | int) for item in value):
    raise ValueError("Invalid content selector")
  return tuple(value)


def resource_info(read: Read) -> tuple[str, str]:
  """URI prefix and display name of a replayable local read."""
  base = f"inkcre://blocks/{read.block}"
  if isinstance(read, BlockRead):
    return f"{base}/content/{read.mode}", f"Block {read.block} {read.mode} content"
  return (
    f"{base}/resolver/{read.method}/{encode_json(read.arguments)}",
    f"Block {read.block} Resolver method {read.method}",
  )


def method_read(block_id: int, method: str, arguments: str) -> ResolverMethodCall:
  decoded = decode_json(arguments)
  if not isinstance(decoded, dict):
    raise ValueError("Resolver method arguments must be an object")
  # Resource reads replay a projection, never the action that prepared it.
  decoded.pop("materialize_missing", None)
  return ResolverMethodCall(block=block_id, method=method, arguments=decoded)


async def read_content(block: BlockModel, mode: ContentMode) -> object:
  if mode == "raw":
    return block.content
  if mode == "hydrated":
    return await block.get_hydrated_content()
  return await ResolverManager.get(block).get_solved_content()


def select_value(value: object, path: Selector) -> object:
  for part in path:
    if isinstance(part, int) and isinstance(value, list | tuple):
      value = value[part]
    elif (fields := projection_fields(value)) is not None:
      value = fields[part]
    else:
      raise ValueError("Content selector no longer matches the live value")
  return value


def text_size(text: str) -> int:
  return len(text) if text.isascii() else len(text.encode())


def project_value(
  value: object,
  *,
  prefix: str,
  compact_files: dict[int, pydantic.JsonValue] | None = None,
) -> tuple[pydantic.JsonValue, list[Resource]]:
  """Collect binary resources in traversal order. Compact reads also index files."""
  resources: list[Resource] = []
  text_bytes = 0

  def project(item: object, path: Selector, mime: str | None) -> pydantic.JsonValue:
    nonlocal text_bytes
    if isinstance(item, bytes):
      uri = f"{prefix}/blob/{encode_selector(path)}"
      link: Resource = {"uri": uri, "size": len(item)}
      descriptor: dict[str, pydantic.JsonValue] = {"resource": uri, "size": len(item)}
      if mime is not None:
        link["mime_type"] = descriptor["mime_type"] = mime
      resources.append(link)
      return descriptor
    if compact_files is not None and isinstance(item, str):
      size = text_size(item)
      if text_bytes + size > INLINE_BUDGET:
        uri = f"{prefix}/text/{encode_selector(path)}"
        descriptor: dict[str, pydantic.JsonValue] = {"resource": uri, "size": size}
        if len(json.dumps(descriptor)) < size:
          return descriptor
      text_bytes += size
    if item is None or isinstance(item, str | int | float | bool):
      return item
    if isinstance(item, datetime.datetime | datetime.date | datetime.time):
      return item.isoformat()
    if isinstance(item, enum.Enum):
      return project(item.value, path, mime)
    if (fields := projection_fields(item)) is not None:
      types = (
        fields.get(key) for key in ("detected_media_type", "media_type", "mime_type")
      )
      mime = next((value for value in types if isinstance(value, str)), mime)
      result: dict[str, pydantic.JsonValue] = {}
      for key, child in fields.items():
        if not isinstance(key, str):
          raise TypeError("Projected mappings must have string keys")
        result[key] = project(child, (*path, key), mime)
      if isinstance(item, BlockModel) and item.storage is not None:
        attributes = {}
        if (metadata := item.file_metadata) is not None:
          attributes["file_metadata"] = metadata.model_dump(mode="json")
          result.update(attributes)
        if compact_files is not None and item.id is not None:
          compact_files[item.id] = {**block_preview(item), **attributes}
      return result
    if isinstance(item, list | tuple):
      return [project(child, (*path, i), mime) for i, child in enumerate(item)]
    raise TypeError(f"Unsupported projected content type: {type(item).__name__}")

  return project(value, (), None), resources
