from __future__ import annotations

import base64
import datetime
import enum
import json
import typing

import pydantic
from mcp_types import ResourceLink

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.resolver.inspection import ByteContentFacts
from inkcre_core.schemas.info_base.block import CONTENT_VALUE, BlockMetadata, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

from .contracts import ContentMode, ResolverMethodCall


INLINE_BUDGET = 64 * 1024
type Selector = tuple[str | int, ...]


class BlockRead(typing.NamedTuple):
  block: int
  mode: ContentMode


type Read = BlockRead | ResolverMethodCall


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
  value = CONTENT_VALUE.dump_python(value)
  for part in path:
    if isinstance(value, dict):
      value = value[part]
      continue
    if not isinstance(part, int) or not isinstance(value, list | tuple):
      raise ValueError("Content selector no longer matches the live value")
    value = value[part]
  return value


def text_size(text: str) -> int:
  return len(text) if text.isascii() else len(text.encode())


def _fit_text_fields(
  projected: pydantic.JsonValue,
  fields: list[tuple[Selector, str]],
  prefix: str,
  excess: int,
) -> bool:
  """Replace the fewest text fields that bring the serialized preview under budget."""
  candidates = []
  for path, text in fields:
    size = text_size(json.dumps(text, ensure_ascii=False))
    if size <= len(prefix):
      continue
    link = {"resource": f"{prefix}/text/{encode_selector(path)}", "size": text_size(text)}
    saved = size - text_size(json.dumps(link, ensure_ascii=False))
    if saved > 0:
      candidates.append((saved, path, link))
  for saved, path, link in sorted(candidates, key=lambda item: item[0], reverse=True):
    target: typing.Any = projected
    for key in path[:-1]:
      target = target[key]
    target[path[-1]] = link
    excess -= saved
    if excess <= 0:
      return True
  return False


def _project_value(
  value: object,
  *,
  read: Read,
  block: BlockModel | None = None,
  fields: list[tuple[Selector, str]] | None = None,
) -> tuple[pydantic.JsonValue, list[ResourceLink]]:
  """Link binary values and optionally record addressable text in the source."""
  prefix, title = resource_info(read)
  resources: list[ResourceLink] = []

  def project(item: object, path: Selector, mime: str | None) -> pydantic.JsonValue:
    if isinstance(item, bytes):
      # Only the inspector's actual source bytes can bypass a second solve.
      if (
        path == ("content",)
        and isinstance(value, ByteContentFacts)
        and block is not None
        and item is block.cached_hydrated_content
      ):
        uri = f"inkcre://blocks/{read.block}/content/hydrated/blob/root"
      else:
        uri = f"{prefix}/blob/{encode_selector(path)}"
      descriptor: dict[str, pydantic.JsonValue] = {"resource": uri, "size": len(item)}
      if mime is not None:
        descriptor["mime_type"] = mime
      name = f"{title} part" if path else title
      resources.append(ResourceLink(name=name, uri=uri, size=len(item), mime_type=mime))
      return descriptor
    if fields is not None and path and isinstance(item, str):
      # A field bigger than the whole budget never needs JSON escaping for a preview.
      if len(item) >= INLINE_BUDGET:
        return {
          "resource": f"{prefix}/text/{encode_selector(path)}",
          "size": text_size(item),
        }
      fields.append((path, item))
    if item is None or isinstance(item, str | int | float | bool):
      return item
    if isinstance(item, datetime.datetime | datetime.date | datetime.time):
      return item.isoformat()
    if isinstance(item, enum.Enum):
      return project(item.value, path, mime)
    if isinstance(item, dict):
      types = (item.get(key) for key in ("detected_media_type", "media_type", "mime_type"))
      mime = next((value for value in types if isinstance(value, str)), mime)
      result: dict[str, pydantic.JsonValue] = {}
      for key, child in item.items():
        if not isinstance(key, str):
          raise TypeError("Projected mappings must have string keys")
        result[key] = project(child, (*path, key), mime)
      return result
    if isinstance(item, list | tuple):
      return [project(child, (*path, i), mime) for i, child in enumerate(item)]
    raise TypeError(f"Unsupported projected content type: {type(item).__name__}")

  return project(CONTENT_VALUE.dump_python(value), (), None), resources


def resource_text(value: object, read: Read) -> str:
  if isinstance(value, str):
    return value
  projected, _ = _project_value(value, read=read)
  return json.dumps(projected, ensure_ascii=False)


type _Delivery = tuple[pydantic.JsonValue, list[ResourceLink], str]


def stored_delivery(read: Read) -> _Delivery:
  prefix, title = resource_info(read)
  uri = f"{prefix}/blob/root"
  return {"resource": uri}, [ResourceLink(name=title, uri=uri)], uri


def content_delivery(value: object, read: Read, block: BlockModel) -> _Delivery:
  prefix, title = resource_info(read)
  compact = (
    isinstance(read, BlockRead) and read.mode == "solved" and not isinstance(value, str)
  )
  fields: list[tuple[Selector, str]] | None = [] if compact else None
  projected, links = _project_value(value, read=read, block=block, fields=fields)
  if isinstance(value, bytes):
    return projected, links, f"{prefix}/blob/root"

  uri = f"{prefix}/text/root"
  text = value if isinstance(value, str) else json.dumps(projected, ensure_ascii=False)
  size = text_size(text)
  if size <= INLINE_BUDGET or (
    fields and _fit_text_fields(projected, fields, prefix, size - INLINE_BUDGET)
  ):
    return projected, links, uri
  if fields is not None:
    # The full read keeps all strings and uses the original paths for binary parts.
    size = text_size(resource_text(value, read))
  reference: dict[str, pydantic.JsonValue] = {"resource": uri, "size": size}
  return reference, [ResourceLink(name=title, uri=uri, size=size), *links], uri
