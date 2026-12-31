import vobject  # pyrefly: ignore[untyped-import]

from app.business.info_base.resolver import Resolver, TextProjectionContext
from app.business.info_base.resolver.label import format_label
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockModel
from .codec import CALENDAR_COMPONENTS
from .schema import (
  CALENDAR,
  COLLECTION,
  CONTACT,
  LEGACY_CALENDAR,
  LEGACY_COLLECTION,
  LEGACY_CONTACT,
  PROPERTY_PREFIX,
  CollectionContent,
  GraphContent,
  PropertyLink,
  ResourceContent,
)


class LegacyCollectionResolver(
  Resolver[CollectionContent, str], rso_type=LEGACY_COLLECTION
):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    return CollectionContent.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ):
    content = await self._get_solved_content(refresh=refresh)
    return content.props.get("D:displayname", content.path)

  async def get_label(self, *, refresh=False):
    return format_label("DAV", await self.get_text(refresh=refresh))


_CALENDAR_FIELDS = frozenset(
  """UID SUMMARY DESCRIPTION LOCATION COMMENT CATEGORIES CONTACT URL RESOURCES
  ORGANIZER ATTENDEE DTSTART DUE DTEND DURATION STATUS COMPLETED PRIORITY
  PERCENT-COMPLETE RRULE RDATE EXDATE EXRULE RECURRENCE-ID""".split()
)


def _calendar_lexical_text(text: str) -> str:
  # Decode folded and escaped text, keeping dates in their original zone and wire format.
  calendar = vobject.readOne(text, transform=False)
  values = []
  for component in calendar.components():
    if component.name not in CALENDAR_COMPONENTS:
      continue
    for prop in component.lines():
      if prop.name not in _CALENDAR_FIELDS:
        continue
      for param in ("TZID", "CN"):
        values.extend(prop.params.get(param, ()))
      value = prop.value
      values.append(",".join(value) if isinstance(value, list) else value)
  return "\n".join(value for value in values if isinstance(value, str) and value)


class LegacyCalendarResolver(Resolver[ResourceContent, str], rso_type=LEGACY_CALENDAR):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    return ResourceContent.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _local_calendar(self, *, refresh: bool) -> str:
    return (await self._get_solved_content(refresh=refresh)).text

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ):
    if context == "lexical":
      return _calendar_lexical_text(await self._local_calendar(refresh=refresh))
    return (await self._get_solved_content(refresh=refresh)).text

  async def get_label(self, *, refresh=False):
    parsed = vobject.readOne(await self._local_calendar(refresh=refresh))
    for component in parsed.components():
      if component.name in CALENDAR_COMPONENTS:
        return format_label(component.name, str(component.getChildValue("summary", "")))
    raise ValueError("Calendar resource has no supported component")


class LegacyContactResolver(Resolver[ResourceContent, str], rso_type=LEGACY_CONTACT):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    return ResourceContent.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh=False,
    materialize_missing=True,
  ):
    return (await self._get_solved_content(refresh=refresh)).text

  async def get_label(self, *, refresh=False):
    parsed = vobject.readOne(await self.get_text(refresh=refresh))
    return format_label("contact", str(parsed.getChildValue("fn", "")))


class CollectionResolver(LegacyCollectionResolver, rso_type=COLLECTION):
  pass


async def solve_resource(block_id: int) -> ResourceContent:
  from app.persistence.info_base.uow import graph_uow

  async with graph_uow(repeatable_read=True) as uow:
    block = await uow.blocks.get(block_id)
    if block is None:
      raise LookupError("DAV resource is missing")
    return await compose_resource(block, uow)


async def compose_resource(block: BlockModel, uow: GraphUnitOfWork) -> ResourceContent:
  from .codec import PropertyValue, compose
  from .graph import semantic_value

  assert block.id is not None
  content = GraphContent.model_validate_json(block.content)
  properties = []
  for relation in await uow.relations.get(block.id, include_in=False):
    if not relation.content.startswith(PROPERTY_PREFIX):
      continue
    target = await uow.blocks.get(relation.to_block_id)
    if target is None:
      raise LookupError("DAV property target is missing")
    properties.append(
      PropertyValue(
        PropertyLink.from_relation(relation.content), await semantic_value(target, uow)
      )
    )
  return ResourceContent(href=content.href, text=compose(content.remainder, properties))


class CalendarResolver(LegacyCalendarResolver, rso_type=CALENDAR):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    return await solve_resource(self.block_id)

  async def _local_calendar(self, *, refresh: bool) -> str:
    canonical = GraphContent.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )
    return canonical.remainder


class ContactResolver(LegacyContactResolver, rso_type=CONTACT):
  async def _get_solved_content(self, *, refresh=False, materialize_missing=True):
    return await solve_resource(self.block_id)

  async def get_label(self, *, refresh=False):
    canonical = GraphContent.model_validate_json(
      await self.get_raw_content(refresh=refresh)
    )
    parsed = vobject.readOne(canonical.remainder)
    return format_label("contact", str(parsed.getChildValue("fn", "")))
