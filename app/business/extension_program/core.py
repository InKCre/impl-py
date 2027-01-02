"""Core file actions exposed by a Sink's explicit inkcre/core grant."""

import asyncio
from collections import defaultdict
from typing import Annotated, TypedDict

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from inkcre_core.business.info_base.files import (
  FILE_RESOLVER,
  ZIP_MEMBER,
  FileError,
  pdf_pages,
  read_file,
  resolve_file,
  store_members,
  unzip,
)
from inkcre_core.libs.obsrv.telemetry import operation
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm

from .contract import ExtensionProgram, Function, FunctionError, ProgramContext

CORE_IDENTITY = "inkcre/core"
ZIP_MANIFEST = "core.zip.manifest:"
ZIP_POSITION = "core.zip.position:"


class FileInput(BaseModel):
  model_config = ConfigDict(extra="forbid")
  file: Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class FileResult(TypedDict):
  id: int
  filename: str


def _result(block: BlockModel) -> FileResult:
  assert block.id is not None
  metadata = block.file_metadata
  return {"id": block.id, "filename": (metadata.filename if metadata else None) or "file"}


class PDFResult(TypedDict):
  id: int
  page_count: int


async def open_pdf(context: ProgramContext, args: FileInput) -> PDFResult:
  try:
    block = await resolve_file(context.graph, args.file)
    identity = _result(block)["id"]
    documents = context.state.setdefault("core.pdf", {})
    if identity not in documents:
      raw = await read_file(context.graph, block)
      with operation("file.pdf"):
        documents[identity] = await asyncio.to_thread(pdf_pages, raw, context.password)
    return {"id": identity, "page_count": len(documents[identity])}
  except FileError as error:
    raise FunctionError(str(error), reason=error.reason) from None


class ZipResult(TypedDict):
  files: list[FileResult]
  complete: bool
  missing: int | None
  reason: str


async def extract_zip(context: ProgramContext, args: FileInput) -> ZipResult:
  graph = context.graph
  try:
    archive = await resolve_file(graph, args.file)
  except FileError as error:
    raise FunctionError(str(error), reason=error.reason) from None
  archive_id = _result(archive)["id"]
  await graph.blocks.acquire_transaction_lock(f"{ZIP_MEMBER}:{archive_id}")
  existing = await graph.blocks.get_incoming_blocks(
    archive_id, ZIP_MEMBER, resolvers=(FILE_RESOLVER,)
  )
  found = {_result(block)["id"]: block for block in existing}
  manifests = await graph.relations.get_outgoing_many(
    (archive_id,), content_prefix=ZIP_MANIFEST
  )
  expected = int(manifests[0].content.removeprefix(ZIP_MANIFEST)) if manifests else None
  positions_index = {
    int(link.content.removeprefix(ZIP_POSITION)): link.to_
    for link in await graph.relations.get_outgoing_many(
      (archive_id,), content_prefix=ZIP_POSITION
    )
  }
  positions = {
    index: found[identity]
    for index, identity in positions_index.items()
    if identity in found
  }
  if expected is not None and len(positions) == expected:
    return ZipResult(
      files=[_result(positions[i]) for i in range(expected)],
      complete=True,
      missing=0,
      reason="",
    )
  try:
    raw = await read_file(graph, archive)
    secret = context.password
    password = secret.get_secret_value().encode("utf-8") if secret is not None else None
    with operation("file.unzip"):
      members = await asyncio.to_thread(unzip, raw, password)
  except FileError as error:
    if existing or expected is not None:
      return ZipResult(
        files=[_result(block) for block in existing],
        complete=False,
        missing=None if expected is None else expected - len(positions),
        reason=str(error),
      )
    raise FunctionError(str(error), reason=error.reason) from None

  links = []
  if expected is None:
    links.append(
      RelationCreateForm(
        from_=archive_id, to_=archive_id, content=f"{ZIP_MANIFEST}{len(members)}"
      )
    )
    legacy = defaultdict(list)
    for block in existing:
      try:
        legacy[_result(block)["filename"], await read_file(graph, block)].append(block)
      except FileError:
        continue
    for index, member in enumerate(members):
      saved = legacy[member.name, member.data]
      if saved:
        block = saved.pop()
        positions[index] = block
        links.append(
          RelationCreateForm(
            from_=archive_id, to_=_result(block)["id"], content=f"{ZIP_POSITION}{index}"
          )
        )

  lost_edges = {
    identity: index for index, identity in positions_index.items() if index not in positions
  }
  for block in await graph.blocks.get_many(tuple(lost_edges)):
    if block.resolver == FILE_RESOLVER:
      identity = _result(block)["id"]
      positions[lost_edges[identity]] = block
      links.append(RelationCreateForm(from_=identity, to_=archive_id, content=ZIP_MEMBER))

  missing = [
    (index, member) for index, member in enumerate(members) if index not in positions
  ]
  with operation("file.store"):
    blocks = await store_members(graph, [member for _, member in missing])
  for (index, _), block in zip(missing, blocks, strict=True):
    positions[index] = block
    identity = _result(block)["id"]
    links.extend(
      (
        RelationCreateForm(from_=identity, to_=archive_id, content=ZIP_MEMBER),
        RelationCreateForm(
          from_=archive_id, to_=identity, content=f"{ZIP_POSITION}{index}"
        ),
      )
    )
  await graph.relations.create_many(links)
  return ZipResult(
    files=[_result(positions[i]) for i in range(len(members))],
    complete=True,
    missing=0,
    reason="",
  )


CORE_PROGRAM = ExtensionProgram(
  "Core file operations.",
  "Read file Blocks with read_blocks. Follow core.zip.member from a member to its ZIP.",
  (
    Function(
      "open_pdf",
      "Open a PDF for this action only, without storing a plaintext copy",
      FileInput,
      TypeAdapter(PDFResult),
      open_pdf,
      writes=True,
    ),
    Function(
      "extract_zip",
      "Extract a ZIP from a file or attachment Block to Core file Blocks",
      FileInput,
      TypeAdapter(ZipResult),
      extract_zip,
      writes=True,
    ),
  ),
  write_guide=(
    'In run_extension_action use script core_extract_zip({"file": 123}). '
    'For PDF call core_open_pdf({"file": 123}) before import in the same script. '
    "If a file needs a password, ask the user to provide it in the conversation. "
    "Pass it in the tool-level password field. Keep it out of the "
    "script and summary. Check complete before using files. "
    "If incomplete, retry with the password."
  ),
)
