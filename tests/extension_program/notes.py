"""A minimal extension that reads, writes, fails and exports."""

from pydantic import BaseModel, TypeAdapter

from app.business.extension import ExtensionBase
from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  FunctionError,
  ProgramContext,
)
from inkcre_core.schemas.info_base.block import BlockForm

RESOLVER = "tests.notes.note.v1"
LOCK = "tests.notes"


class Nothing(BaseModel):
  pass


class Note(BaseModel):
  text: str


async def add(context: ProgramContext, note: Note) -> int | None:
  await context.graph.blocks.acquire_transaction_lock(LOCK)
  return (
    await context.graph.blocks.create(BlockForm(resolver=RESOLVER, content=note.text))
  ).id


async def texts(context: ProgramContext, _: Nothing) -> list[str]:
  return [row.content for row in await context.graph.blocks.get_by_resolvers((RESOLVER,))]


async def reject(context: ProgramContext, note: Note) -> None:
  raise FunctionError(f"rejected {note.text}")


async def export(context: ProgramContext, note: Note) -> str:
  return await context.publish_download(note.text.encode(), "text/plain", "note.txt")


PROGRAM = ExtensionProgram(
  description="Keep notes",
  guide="Notes guide.",
  write_guide="Writing notes.",
  functions=(
    Function("texts", "List notes.", Nothing, TypeAdapter(list[str]), texts),
    Function("export", "Export a note.", Note, TypeAdapter(str), export),
    Function("add", "Add a note.", Note, TypeAdapter(int), add, writes=True),
    Function("reject", "Refuse a note.", Note, TypeAdapter(None), reject, writes=True),
  ),
)


class Extension(ExtensionBase[Nothing], ext_id="notes", config_cls=Nothing):
  @classmethod
  def python_program(cls):
    return PROGRAM
