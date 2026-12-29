"""The explicit inkcre/people grant controls access to identity decisions."""

from typing import Awaitable, Callable

from pydantic import BaseModel, TypeAdapter

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  FunctionError,
  ProgramContext,
)
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork

from . import identity


def operation[T: BaseModel, Result](
  description: str,
  request: type[T],
  result: type[Result],
  handler: Callable[[GraphUnitOfWork, T], Awaitable[Result]],
  *,
  writes: bool = False,
) -> Function[T]:
  async def call(context: ProgramContext, args: T) -> Result:
    try:
      return await handler(context.graph, args)
    except identity.Conflict as error:
      raise FunctionError(str(error)) from error

  return Function(handler.__name__, description, request, TypeAdapter(result), call, writes)


PROGRAM = ExtensionProgram(
  description="Read confirmed identities of a person. No automatic name matching.",
  guide=(
    'Use people_find({"name": "..."}) for exact names. Keep all namesakes separate. '
    'Use people_get({"person": 123}) for the confirmed source Block IDs and evidence. '
    "Check the period [since, until) against the relevant date. "
    "A card describes a person. Its addresses are not automatically theirs."
  ),
  write_guide=(
    "Create with a fresh UUID key per person, reusing it for retries only. "
    "Confirm only an explicitly verified identity, giving the basis. "
    "Use an existing CalDAV contact, Mail email address, GitHub account, "
    "Bilibili or Twitter user Block. An identity may be shared. "
    "Revoke by relation ID, not by deleting the source."
  ),
  functions=(
    operation(
      "List person IDs for an exact name.", identity.Find, identity.Matches, identity.find
    ),
    operation(
      "Read confirmed links, optionally on a date.",
      identity.Get,
      identity.Profile,
      identity.get,
    ),
    operation(
      "Create a person and return the Block ID.",
      identity.Person,
      int,
      identity.create,
      writes=True,
    ),
    operation(
      "Return the confirmed relation ID.",
      identity.Confirm,
      int,
      identity.confirm,
      writes=True,
    ),
    operation(
      "Remove only a confirmed link of this person.",
      identity.Revoke,
      bool,
      identity.revoke,
      writes=True,
    ),
  ),
)
