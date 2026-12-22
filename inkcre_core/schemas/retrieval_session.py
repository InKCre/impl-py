from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, Index, LargeBinary
from sqlmodel import Field, SQLModel

from inkcre_core.database_contract import INTERNAL_SCHEMA


class RetrievalSession(SQLModel, table=True):
  __tablename__ = "retrieval_program_sessions"  # type: ignore

  __table_args__ = (
    Index("ix_retrieval_program_sessions_expires_at", "expires_at"),
    {"schema": INTERNAL_SCHEMA},
  )

  id: UUID = Field(primary_key=True)
  version: str
  turn: int
  expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
  projection_data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
  snapshot: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
