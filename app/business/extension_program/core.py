"""Core file actions exposed by a Sink's explicit inkcre/core grant."""

import asyncio
from typing import Annotated, TypedDict

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from inkcre_core.business.info_base.files import (
  FILE_RESOLVER,
  ZIP_MEMBER,
  FileError,
  read_file,
  store_members,
  unzip,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm

from .contract import ExtensionProgram, Function, FunctionError, ProgramContext

CORE_IDENTITY = "inkcre/core"


class UnzipInput(BaseModel):
  model_config = ConfigDict(extra="forbid")
  file: Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class FileResult(TypedDict):
  id: int
  filename: str


def _result(block: BlockModel) -> FileResult:
  assert block.id is not None
  metadata = block.file_metadata
  return {"id": block.id, "filename": (metadata.filename if metadata else None) or "file"}


async def extract_zip(context: ProgramContext, args: UnzipInput) -> list[FileResult]:
  graph = context.graph
  await graph.blocks.acquire_transaction_lock(f"{ZIP_MEMBER}:{args.file}")
  archive = await graph.blocks.get(args.file)
  if archive is None:
    raise FunctionError("ZIP file block not found")
  existing = await graph.blocks.get_incoming_blocks(
    args.file, ZIP_MEMBER, resolvers=(FILE_RESOLVER,)
  )
  if existing:
    return [_result(row) for row in existing]
  try:
    raw = await read_file(graph, archive)
    secret = context.password
    password = secret.get_secret_value().encode("utf-8") if secret is not None else None
    members = await asyncio.to_thread(unzip, raw, password)
  except FileError as error:
    raise FunctionError(str(error)) from None

  blocks = await store_members(graph, members)
  result = [_result(block) for block in blocks]
  await graph.relations.create_many(
    RelationCreateForm(from_=row["id"], to_=args.file, content=ZIP_MEMBER) for row in result
  )
  return result


CORE_PROGRAM = ExtensionProgram(
  "Core file operations.",
  "Read file Blocks with read_blocks. Follow core.zip.member from a member to its ZIP.",
  (
    Function(
      "extract_zip",
      "Extract a ZIP to Core file Blocks",
      UnzipInput,
      TypeAdapter(list[FileResult]),
      extract_zip,
      writes=True,
    ),
  ),
  write_guide=(
    'In run_extension_action use script core_extract_zip({"file": 123}). '
    "Set the tool-level password field for encrypted ZIPs. Keep it out of the "
    "script and summary. A repeated call returns the existing files."
  ),
)
