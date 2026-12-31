"""Repeated column policies. Each declaration needs a fresh SQLAlchemy Column."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field


def bigint_identity():
  return Field(
    default=None, sa_column=sa.Column(sa.BigInteger, sa.Identity(), primary_key=True)
  )


def serial_id():
  return Field(
    default=None, sa_column=sa.Column(sa.Integer, primary_key=True, autoincrement=True)
  )


def current_timestamp(*, nullable: bool = False):
  return Field(
    default=None,
    sa_column=sa.Column(
      sa.TIMESTAMP(timezone=True),
      nullable=nullable,
      server_default=sa.text("CURRENT_TIMESTAMP"),
    ),
  )


def optional_timestamp():
  return Field(
    default=None, sa_column=sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
  )


def json_object():
  return Field(
    default_factory=dict,
    sa_column=sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
  )


def flag(default: bool):
  return Field(
    default=default,
    sa_column=sa.Column(
      sa.Boolean, nullable=False, server_default=sa.true() if default else sa.false()
    ),
  )
