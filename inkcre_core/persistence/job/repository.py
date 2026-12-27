from collections.abc import Collection, Mapping, Sequence
import typing

import sqlalchemy
import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.utils.pagination import keyset_page


_JOBS: sqlalchemy.Table = getattr(JobModel, "__table__")


class JobRepository(Repository):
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

  async def activity(self, types: Collection[str]) -> dict[str, list[JobModel]]:
    """Installed types and their newest overall, pending and running jobs, newest first."""
    kind = sqlmodel.col(JobTypeModel.id)
    key = sqlmodel.col(JobModel.id)
    status = sqlmodel.col(JobModel.status)
    latest = (
      sqlalchemy.select(key)
      .where(sqlmodel.col(JobModel.type) == kind)
      .order_by(key.desc())
      .limit(1)
      .correlate(JobTypeModel)
    )
    heads = (
      latest.scalar_subquery(),
      latest.where(status == JobStatus.PENDING).scalar_subquery(),
      latest.where(status == JobStatus.RUNNING).scalar_subquery(),
    )
    statement = (
      sqlalchemy.select(kind, sqlalchemy.Nullable(JobModel))
      .outerjoin(JobModel, key.in_(heads))
      .where(kind.in_(types))
      .order_by(key.desc())
    )
    result: dict[str, list[JobModel]] = {}
    for name, job in await self._session.execute(statement):
      jobs = result.setdefault(name, [])
      if job is not None:
        jobs.append(job)
    return result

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
