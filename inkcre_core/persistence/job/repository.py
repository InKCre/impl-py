from collections.abc import Mapping, Sequence
import typing

import sqlalchemy
import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.utils.pagination import keyset_page


_JOBS: sqlalchemy.Table = getattr(JobModel, "__table__")


class JobRepository(Repository):
  async def database_capacity(self) -> tuple[int, bool]:
    query = sqlalchemy.select(
      sqlalchemy.func.pg_database_size(sqlalchemy.func.current_database()),
      sqlalchemy.func.current_setting("transaction_read_only") == "on",
    )
    size, read_only = (await self._session.execute(query)).one()
    return size, read_only

  async def sync_types(self, rows: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(
      JobTypeModel,
      rows,
      "description",
      "parameters_schema",
      "default_timeout_seconds",
    )

  async def get(self, job_id: int) -> JobModel | None:
    return await self._session.get(JobModel, job_id)

  async def get_type(self, type_: str) -> JobTypeModel | None:
    return await self._session.get(JobTypeModel, type_)

  async def recent_by_type(self, types: Sequence[str]) -> dict[str, list[JobModel]]:
    """Return each installed type's latest, pending and running Jobs, newest first."""
    latest = sqlalchemy.func.max(_JOBS.c.id)
    ids = (
      sqlalchemy.select(
        _JOBS.c.type,
        latest.label("latest"),
        latest.filter(_JOBS.c.status == JobStatus.PENDING).label("pending"),
        latest.filter(_JOBS.c.status == JobStatus.RUNNING).label("running"),
      )
      .where(_JOBS.c.type.in_(types))
      .group_by(_JOBS.c.type)
      .subquery()
    )
    type_id = sqlmodel.col(JobTypeModel.id)
    statement = (
      sqlalchemy.select(type_id, JobModel)
      .select_from(JobTypeModel)
      .outerjoin(ids, ids.c.type == type_id)
      .outerjoin(JobModel, _JOBS.c.id.in_([ids.c.latest, ids.c.pending, ids.c.running]))
      .where(type_id.in_(types))
      .order_by(_JOBS.c.id.desc())
    )
    result: dict[str, list[JobModel]] = {}
    for type_, job in await self._session.execute(statement):
      jobs = result.setdefault(type_, [])
      if job is not None:
        jobs.append(job)
    return result

  async def try_admission_lock(self, name: str) -> bool:
    return bool(
      await self._session.scalar(
        sqlalchemy.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
        {"name": name},
      )
    )

  async def create(self, job: JobModel) -> JobModel:
    await self._save_and_refresh(job)
    return job

  async def list_types(
    self, *, limit: int | None, cursor: str | None
  ) -> tuple[list[JobTypeModel], str | None]:
    return await self._page(JobTypeModel, lambda row: row.id, limit, cursor)

  async def list_jobs(
    self,
    *,
    limit: int,
    cursor: int | None,
    type_: str | None,
    status: JobStatus | None,
    source: int | None = None,
  ):
    statement = sqlmodel.select(JobModel).order_by(sqlmodel.col(JobModel.id).desc())
    if cursor is not None:
      statement = statement.where(sqlmodel.col(JobModel.id) < cursor)
    if type_ is not None:
      statement = statement.where(JobModel.type == type_)
    if status is not None:
      statement = statement.where(JobModel.status == status)
    if source is not None:
      parameters = sqlmodel.col(JobModel.parameters)
      statement = statement.where(parameters.contains({"source": source}))
    rows = list((await self._session.scalars(statement.limit(limit + 1))).all())
    return keyset_page(rows, limit, lambda row: row.id)

  async def abort(self, job_id: int) -> JobModel | None:
    await self._session.execute(
      sqlalchemy.update(_JOBS)
      .where(
        _JOBS.c.id == job_id,
        _JOBS.c.status.in_((JobStatus.PENDING, JobStatus.RUNNING)),
      )
      .values(
        abort_requested=True,
        status=sqlalchemy.case(
          (
            _JOBS.c.status == JobStatus.PENDING,
            sqlalchemy.cast(JobStatus.ABORTED.value, _JOBS.c.status.type),
          ),
          else_=_JOBS.c.status,
        ),
      )
    )
    return await self.get(job_id)

  async def abort_requests(self, active_ids: tuple[int, ...]):
    return tuple(
      await self._session.scalars(
        sqlmodel.select(JobModel.id).where(
          sqlmodel.col(JobModel.id).in_(active_ids),
          sqlmodel.col(JobModel.abort_requested).is_(True),
        )
      )
    )

  async def claim(self, job_id: int) -> JobModel | None:
    result = await self._session.scalars(
      sqlalchemy.update(JobModel)
      .where(
        sqlmodel.col(JobModel.id) == job_id,
        sqlmodel.col(JobModel.status) == JobStatus.PENDING,
        # A release holds the exclusive side across its last idle check and switchover.
        sqlalchemy.text(
          "pg_try_advisory_xact_lock_shared(hashtextextended('inkcre.job.admission', 0))"
        ),
      )
      .values(status=JobStatus.RUNNING)
      .returning(JobModel)
    )
    return result.one_or_none()

  async def close(self, job: JobModel, status: JobStatus) -> bool:
    result = await self._session.execute(
      sqlalchemy.update(_JOBS)
      .where(_JOBS.c.id == job.id, _JOBS.c.status == JobStatus.RUNNING)
      .values(status=status, state=job.state)
    )
    return bool(typing.cast(sqlalchemy.CursorResult, result).rowcount)

  async def expire_overdue(self) -> int:
    result = await self._session.execute(
      sqlalchemy.update(_JOBS)
      .where(
        _JOBS.c.status == JobStatus.RUNNING,
        sqlalchemy.text(
          "started_at + timeout_seconds * interval '1 second' <= statement_timestamp()"
        ),
      )
      .values(status=JobStatus.TIMED_OUT)
    )
    return typing.cast(sqlalchemy.CursorResult, result).rowcount or 0

  async def next_timeout_seconds(self) -> float | None:
    """Use the same database clock and deadline as expire_overdue."""
    remaining = (
      sqlalchemy.extract(
        "epoch", _JOBS.c.started_at - sqlalchemy.func.statement_timestamp()
      )
      + _JOBS.c.timeout_seconds
    )
    seconds = await self._session.scalar(
      sqlalchemy.select(sqlalchemy.func.min(remaining)).where(
        _JOBS.c.status == JobStatus.RUNNING
      )
    )
    return max(0.0, float(seconds)) if seconds is not None else None

  async def pending(self):
    return tuple(
      await self._session.scalars(
        sqlmodel.select(JobModel).where(JobModel.status == JobStatus.PENDING)
      )
    )
