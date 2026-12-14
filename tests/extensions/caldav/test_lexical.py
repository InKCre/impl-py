"""Index local calendar values while keeping the resolved wire document intact."""

from unittest.mock import AsyncMock

import pytest

from extensions.caldav import resolver
from extensions.caldav.schema import (
  CALENDAR,
  LEGACY_CALENDAR,
  GraphContent,
  ResourceContent,
)
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.schemas.info_base.block import BlockModel

CALENDAR_TEXT = "\r\n".join(
  [
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//ProtocolOnly//EN",
    "BEGIN:VTODO",
    "UID:task@example.org",
    "SUMMARY:InKC",
    " re\\, review",
    "DESCRIPTION:notes\\nroom\\;B",
    "DTSTART;TZID=Asia/Hong_Kong:20261214T100000",
    "DUE:20261214T120000Z",
    "STATUS:COMPLETED",
    "RRULE:FREQ=WEEKLY;BYDAY=MO,FR",
    "EXDATE:20261221T020000Z,20261225T020000Z",
    'ATTENDEE;CN="Lin: Lan":mailto:lin@example.org',
    "RELATED-TO:unrelated",
    "ATTACH;VALUE=BINARY;ENCODING=BASE64:YWJj",
    "BEGIN:VALARM",
    "DESCRIPTION:alarm-only",
    "END:VALARM",
    "END:VTODO",
    "BEGIN:VTODO",
    "UID:task@example.org",
    "RECURRENCE-ID:20261228T020000Z",
    "SUMMARY:exception",
    "END:VTODO",
    "END:VCALENDAR",
    "",
  ]
)


@pytest.mark.parametrize("kind", [LEGACY_CALENDAR, CALENDAR])
def test_calendar_index_uses_local_values_only(kind, async_runner, monkeypatch):
  legacy = kind == LEGACY_CALENDAR
  local = (
    ResourceContent(href="fixture.ics", text=CALENDAR_TEXT)
    if legacy
    else GraphContent(href="fixture.ics", remainder=CALENDAR_TEXT)
  )
  block = BlockModel(id=1, resolver=kind, content=local.model_dump_json())
  solved = ResourceContent(
    href="fixture.ics",
    text=CALENDAR_TEXT.replace("BEGIN:VALARM", "URL:https://linked.test\r\nBEGIN:VALARM"),
  )
  graph = AsyncMock(return_value=solved)
  monkeypatch.setattr(resolver, "solve_resource", graph)

  projection = async_runner.run(LexicalRetrievalManager._project(block))
  graph.assert_not_awaited()
  assert projection.label == "VTODO <InKCre, review>"
  assert projection.text == (
    "task@example.org\nInKCre, review\nnotes\nroom;B\nAsia/Hong_Kong\n"
    "20261214T100000\n20261214T120000Z\nCOMPLETED\nFREQ=WEEKLY;BYDAY=MO,FR\n"
    "20261221T020000Z,20261225T020000Z\nLin: Lan\nmailto:lin@example.org\n"
    "task@example.org\n20261228T020000Z\nexception"
  )

  assert async_runner.run(block.get_context_as_text()) == (
    CALENDAR_TEXT if legacy else solved.text
  )
