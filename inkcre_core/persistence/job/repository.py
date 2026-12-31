from collections.abc import Mapping, Sequence
import typing

import sqlalchemy
import sqlmodel

from inkcre_core.database_contract.jobs import SOURCE_BACKFILL, SOURCE_COLLECT
from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.source import SourceModel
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

  async def latest_and_open(self, type_: str) -> list[JobModel]:
    """Newest attempt and any earlier live requests, newest first."""
    latest = (
      sqlalchemy.select(_JOBS.c.id)
      .where(_JOBS.c.type == type_)
      .order_by(_JOBS.c.id.desc())
      .limit(1)
      .scalar_subquery()
    )
    live = _JOBS.c.status.in_((JobStatus.PENDING, JobStatus.RUNNING))
    statement = (
      sqlmodel.select(JobModel)
      .where(_JOBS.c.type == type_, live | (_JOBS.c.id == latest))
      .order_by(_JOBS.c.id.desc())
    )
    return list(await self._session.scalars(statement))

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

  async def claim(
    self, job_id: int, *, invalid_for: dict[str, typing.Any] | None = None
  ) -> JobModel | None:
    claim = sqlalchemy.update(JobModel).where(
      _JOBS.c.id == job_id, _JOBS.c.status == JobStatus.PENDING
    )
    if invalid_for is not None:
      # A previous Peer must not fail a request accepted by a newer catalog.
      claim = claim.where(
        _JOBS.c.type == JobTypeModel.id,
        sqlmodel.col(JobTypeModel.parameters_schema) == invalid_for,
      )
    result = await self._session.scalars(
      claim.values(status=JobStatus.RUNNING).returning(JobModel)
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

  async def pending(
    self, types: Sequence[str], sources: Sequence[str], job_id: int | None = None
  ):
    query = sqlmodel.select(JobModel.id, JobModel.type, JobModel.parameters).where(
      JobModel.status == JobStatus.PENDING, _JOBS.c.type.in_(types)
    )
    if job_id is not None:
      query = query.where(JobModel.id == job_id)
    # New submissions store numeric source IDs. Other shapes still go to the
    # handler for decoding. Never cast untrusted JSON to an integer in a poll.
    source = _JOBS.c.parameters["source"]
    local = sqlmodel.select(sqlalchemy.func.to_jsonb(SourceModel.id)).where(
      sqlmodel.col(SourceModel.type).in_(sources)
    )
    query = query.where(
      _JOBS.c.type.not_in((SOURCE_COLLECT.id, SOURCE_BACKFILL.id))
      | sqlalchemy.func.jsonb_typeof(source).is_distinct_from("number")
      | source.in_(local)
    )
    return (await self._session.execute(query)).tuples().all()
