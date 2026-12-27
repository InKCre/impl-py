import datetime
import enum
import typing

import pydantic
import sqlalchemy
import sqlmodel

from inkcre_core.schemas import fields


JobTypeID: typing.TypeAlias = str
JobID: typing.TypeAlias = int


class JobStatus(enum.StrEnum):
  PENDING = "pending"
  RUNNING = "running"
  FINISHED = "finished"
  FAILED = "failed"
  TIMED_OUT = "timed_out"
  ABORTED = "aborted"

  @property
  def terminal(self) -> bool:
    return self not in {self.PENDING, self.RUNNING}


class JobTypeModel(sqlmodel.SQLModel, table=True):
  """Database projection of one exact runtime Job Handler contract."""

  __tablename__ = "job_types"  # type: ignore
  __table_args__ = (
    sqlalchemy.CheckConstraint(
      "default_timeout_seconds > 0",
      name="job_types_default_timeout_seconds_positive",
    ),
  )

  id: JobTypeID = sqlmodel.Field(primary_key=True, sa_type=sqlalchemy.Text)
  description: str = sqlmodel.Field(sa_type=sqlalchemy.Text)
  parameters_schema: dict[str, typing.Any] = fields.json_object()
  default_timeout_seconds: int = sqlmodel.Field(
    gt=0,
    sa_column=sqlalchemy.Column(sqlalchemy.Integer, nullable=False),
  )


class JobModel(sqlmodel.SQLModel, table=True):
  """One durable execution opportunity for an exact registered command."""

  __tablename__ = "jobs"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index("jobs_status_idx", "status"),
    sqlalchemy.CheckConstraint(
      "octet_length(submission_traceparent) <= 512",
      name="jobs_submission_traceparent_capacity",
    ),
    sqlalchemy.CheckConstraint(
      "octet_length(submission_tracestate) <= 512",
      name="jobs_submission_tracestate_capacity",
    ),
    sqlalchemy.CheckConstraint(
      "timeout_seconds > 0",
      name="jobs_timeout_seconds_positive",
    ),
    sqlalchemy.CheckConstraint(
      "(status = 'pending' AND started_at IS NULL AND closed_at IS NULL) OR "
      "(status = 'running' AND started_at IS NOT NULL AND closed_at IS NULL) OR "
      "(status IN ('finished', 'failed', 'timed_out', 'aborted') "
      "AND closed_at IS NOT NULL)",
      name="jobs_lifecycle_timestamps_valid",
    ),
  )

  id: JobID | None = fields.bigint_identity()
  type: JobTypeID = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      sqlalchemy.Text,
      sqlalchemy.ForeignKey("job_types.id", onupdate="CASCADE", ondelete="RESTRICT"),
      nullable=False,
    )
  )
  parameters: dict[str, typing.Any] = fields.json_object()
  submission_traceparent: str | None = sqlmodel.Field(default=None, sa_type=sqlalchemy.Text)
  submission_tracestate: str | None = sqlmodel.Field(default=None, sa_type=sqlalchemy.Text)
  state: dict[str, typing.Any] = fields.json_object()
  abort_requested: bool = fields.flag(default=False)
  timeout_seconds: int = sqlmodel.Field(
    gt=0,
    sa_column=sqlalchemy.Column(sqlalchemy.Integer, nullable=False),
  )
  status: JobStatus = sqlmodel.Field(
    default=JobStatus.PENDING,
    sa_column=sqlalchemy.Column(
      sqlalchemy.Enum(
        JobStatus,
        name="jobstatus",
        values_callable=lambda values: [value.value for value in values],
        inherit_schema=True,
      ),
      nullable=False,
      server_default=JobStatus.PENDING.value,
    ),
  )
  created_at: datetime.datetime = fields.current_timestamp()
  started_at: datetime.datetime | None = fields.optional_timestamp()
  closed_at: datetime.datetime | None = fields.optional_timestamp()


class JobCreateForm(pydantic.BaseModel, extra="forbid"):
  type: JobTypeID
  parameters: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
  timeout_seconds: int | None = pydantic.Field(default=None, gt=0)
