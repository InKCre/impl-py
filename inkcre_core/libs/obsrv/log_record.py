__all__ = [
  "LogModel",
  "adapt_log_record",
  "logging_scope",
  "TRACE_ID",
  "SPAN_ID",
  "ENABLE_LOG_BACKEND",
]

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import datetime
from typing import Mapping, Any, Dict, Optional as Opt, TypedDict
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
import sqlmodel

from inkcre_core.database_contract.constants import PROTOCOL_SCHEMA


TRACE_ID: ContextVar[str | None] = ContextVar("TRACE_ID", default=None)
SPAN_ID: ContextVar[str | None] = ContextVar("SPAN_ID", default=None)
ENABLE_LOG_BACKEND: ContextVar[bool] = ContextVar("ENABLE_LOG_BACKEND", default=False)
"""Whether the log backend emit the logs or not"""


@contextmanager
def logging_scope(trace_id: str, *, enable_backend: bool) -> Generator[None]:
  trace_token = TRACE_ID.set(trace_id)
  backend_token = ENABLE_LOG_BACKEND.set(enable_backend)
  try:
    yield
  finally:
    ENABLE_LOG_BACKEND.reset(backend_token)
    TRACE_ID.reset(trace_token)


LOGGING_TO_OTEL: Mapping[int, int] = {
  10: 5,
  20: 9,
  30: 13,
  40: 17,
  50: 21,
}


def logging_level_to_otel(levelno: int) -> int:
  return LOGGING_TO_OTEL.get(levelno, 9)


class LogModel(sqlmodel.SQLModel, table=True):
  """Log model"""

  __tablename__ = "logs"  # type: ignore
  __table_args__ = {"schema": PROTOCOL_SCHEMA}

  id: Opt[int] = sqlmodel.Field(
    default=None,
    sa_column=sa.Column(sa.BigInteger, primary_key=True, autoincrement=True),
  )
  timestamp: datetime.datetime = sqlmodel.Field(
    default_factory=datetime.datetime.now,
    sa_column=sa.Column(
      sa.TIMESTAMP(timezone=True),
      server_default=sa.text("CURRENT_TIMESTAMP"),
      nullable=False,
    ),
  )
  severity_number: int = sqlmodel.Field(sa_type=sa.SmallInteger)
  severity_text: str = sqlmodel.Field(sa_column=sa.Column(sa.Text, nullable=False))
  body: str = sqlmodel.Field(sa_column=sa.Column(sa.Text, nullable=False))
  trace_id: Opt[str] = sqlmodel.Field(
    default=None,
    sa_column=sa.Column(sa.Text, nullable=True),
  )
  span_id: Opt[str] = sqlmodel.Field(
    default=None,
    sa_column=sa.Column(sa.Text, nullable=True),
  )
  attributes: Dict[str, Any] = sqlmodel.Field(
    sa_type=JSONB,
    default_factory=dict,
    sa_column_kwargs={"server_default": sa.text("'{}'::jsonb")},
  )


# Formatters add message and asctime after LogRecord construction.
_STANDARD_FIELDS = vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys() | {
  "message",
  "asctime",
}


class _LogFields(TypedDict):
  timestamp: datetime.datetime
  severity_number: int
  severity_text: str
  body: str
  trace_id: str | None
  span_id: str | None
  attributes: dict[str, object]


def log_fields(record: logging.LogRecord, *, tz: datetime.tzinfo | None) -> _LogFields:
  attributes = {
    key: value
    for key, value in vars(record).items()
    if key not in _STANDARD_FIELDS and not key.startswith("_")
  }
  return _LogFields(
    timestamp=datetime.datetime.fromtimestamp(record.created, tz),
    severity_number=logging_level_to_otel(record.levelno),
    severity_text=record.levelname,
    body=record.getMessage(),
    trace_id=TRACE_ID.get(),
    span_id=SPAN_ID.get(),
    attributes=attributes,
  )


def adapt_log_record(record: logging.LogRecord) -> LogModel:
  return LogModel(**log_fields(record, tz=None))
