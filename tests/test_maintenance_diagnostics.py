"""The information a reader can still recover after a mixed batch and redaction."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.business.sink.system_resources import job_view
from inkcre_core import Core
from inkcre_core.business.ai.contracts import AIRequestDeclined
from inkcre_core.business.diagnostics import DiagnosticContext
from inkcre_core.business.lexical_retrieval.main import _ReportBuilder as LexicalReport
from inkcre_core.business.semantic_retrieval.main import _ReportBuilder as SemanticReport
from inkcre_core.database_contract.jobs import SEMANTIC_MAINTAIN
from inkcre_core.libs.obsrv import telemetry
from inkcre_core.libs.obsrv.failure import UpstreamResponse, describe_failure
from inkcre_core.libs.obsrv.runtime import ObservationRuntime
from inkcre_core.schemas.job import JobModel, JobStatus

PRIVATE = "not-a-public-value"
REQUEST = "a" * 54 + "=="


def blocked():
  cause = UpstreamResponse(
    httpx.Response(
      403,
      headers={"Server": "CloudFront", "x-amz-cf-id": REQUEST, "set-cookie": PRIVATE},
      text="Request blocked " + PRIVATE,
    )
  )
  error = AIRequestDeclined(PRIVATE)
  error.__cause__ = cause
  return error


@pytest.mark.parametrize("limit", [0, 1, 2, 20, 100])
def test_skips_cannot_hide_failures_or_other_causes(limit):
  report = SemanticReport(3, limit)
  for i in range(75):
    report.record("block", i + 1, "unavailable", "vector_index_disabled")
  for i in range(24):
    report.record(
      "relation",
      i + 1,
      "failed",
      "failed",
      DiagnosticContext("semantic.embed", describe_failure(blocked()), 3600),
    )
  report.record(
    "block",
    76,
    "failed",
    "failed",
    DiagnosticContext("semantic.embed", describe_failure(httpx.ReadTimeout(PRIVATE)), 300),
  )
  result = report.build()
  assert result.failed == 25 and result.unavailable == 75
  assert result.diagnostics_omitted == 100 - limit
  assert len(result.diagnostics) == limit
  if limit and limit < 100:
    assert all(item.outcome == "failed" for item in result.diagnostics)
    assert result.diagnostics[0].entity_type == "relation"
    if limit >= 2:
      assert result.diagnostics[-1].entity == 76
  assert [g.count for g in result.diagnostic_groups] == [75, 24, 1]
  assert result.diagnostic_groups[1].sample_request_id == REQUEST
  assert PRIVATE not in result.model_dump_json()
  row = JobModel(
    type=SEMANTIC_MAINTAIN.id,
    id=23,
    parameters={"profile": 3, "extra": PRIVATE},
    status=JobStatus.FINISHED,
    state=result.model_dump(mode="json"),
  )
  view = job_view(row)
  assert view["parameters"]["profile"] == 3
  assert view["state"]["diagnostic_groups"][1] == {
    "count": 24,
    "reason": "failed",
    "status": 403,
    "category": "cloudfront_blocked",
    "stage": "semantic.embed",
    "outcome": "failed",
    "retry_seconds": 3600,
  }
  assert view["state"]["diagnostic_groups"][2]["category"] == "timeout"
  assert PRIVATE not in str(view) and REQUEST not in str(view)


def test_lexical_report_counts_every_reason_and_keeps_failures_first_under_pressure():
  report = LexicalReport(1)
  report.record(1, "unavailable", "unknown_resolver")
  report.record(2, "failed", "http_403")
  report.record(3, "unavailable", "unknown_resolver")
  result = report.build(None, None)
  assert result.diagnostics[0].block == 2
  assert result.diagnostics_omitted == 2
  assert [g.count for g in result.diagnostic_groups] == [2, 1]


def test_job_reader_accepts_old_reports_and_never_trusts_stored_metadata():
  row = JobModel(
    id=1,
    type=SEMANTIC_MAINTAIN.id,
    status=JobStatus.FAILED,
    state={
      "profile": 3,
      "failed": 1,
      "diagnostics": [
        {"entity": 2, "entity_type": "block", "outcome": "failed", "reason": PRIVATE}
      ],
      "error": PRIVATE,
      "failure": {"inkcre.failure.category": PRIVATE, "inkcre.upstream.status": 403},
    },
  )
  view = job_view(row)
  assert view["state"]["failed"] == 1 and "diagnostic_groups" not in view["state"]
  assert view["failure"]["status"] == 403 and PRIVATE not in str(view)
  row.state["diagnostic_groups"] = [
    None,
    {
      "count": 3,
      "outcome": "failed",
      "reason": PRIVATE,
      "category": PRIVATE,
      "error_type": PRIVATE,
      "stage": PRIVATE,
      "sample_request_id": PRIVATE,
    },
  ]
  assert PRIVATE not in str(job_view(row))


@pytest.mark.parametrize("with_exporter", [False, True])
def test_nested_observations_keep_the_right_job_without_recording_payloads(
  async_runner, with_exporter
):
  async def scenario():
    core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
    backend = MagicMock(write=AsyncMock(), aclose=AsyncMock())
    sink = ObservationRuntime(backend, selected="loki", peer_id="peer")
    core.observability = sink
    sink.start()
    tracer = MagicMock()

    async def worker(identity):
      with (
        telemetry.job_scope(identity),
        pytest.raises(AIRequestDeclined),
        telemetry.operation("ai.embed") as observation,
      ):
        observation.attributes.update(
          {"inkcre.ai.model.id": identity, "inkcre.ai.dialect": "core.heroku-inference.v2"}
        )
        telemetry.set_operation_attribute("gen_ai.response.finish_reasons", ("stop",))
        await asyncio.sleep(0)
        telemetry.emit_event("source.test", {"operation": "test", "secret": PRIVATE})
        raise blocked()

    with core.bind():
      if with_exporter:
        core.telemetry = telemetry._Runtime(tracer=tracer)
      await asyncio.gather(worker(1), worker(2))
      telemetry.emit_event("after", {})
    await core.aclose()
    records = [r for call in backend.write.await_args_list for r in call.args[0]]
    assert len(records) == 5
    assert "inkcre.job.id" not in records[-1].attributes
    for record in records[:-1]:
      assert PRIVATE not in record.model_dump_json()
      attrs = record.attributes
      assert attrs["inkcre.job.id"] in (1, 2)
      if record.kind == "span":
        assert attrs["inkcre.job.id"] == attrs["inkcre.ai.model.id"]
        assert attrs["gen_ai.response.finish_reasons"] == ["stop"]
        assert attrs["error.type"] == "AIRequestDeclined"
        assert attrs["inkcre.upstream.status"] == 403
        assert attrs["inkcre.upstream.request_id"] == REQUEST
        assert attrs["inkcre.failure.category"] == "cloudfront_blocked"
        assert record.severity_number == 17
    if with_exporter:
      assert (
        tracer.start_span.return_value.set_attributes.call_args.args[0][
          "inkcre.upstream.status"
        ]
        == 403
      )

  async_runner.run(scenario())


def test_unread_responses_and_malformed_headers_cannot_break_failure_reporting():
  response = httpx.Response(
    403,
    headers={"Server": "CloudFront", "x-request-id": PRIVATE, "x-amz-cf-id": PRIVATE},
    stream=httpx.ByteStream(b"Request blocked"),
  )
  info = describe_failure(
    httpx.HTTPStatusError(
      PRIVATE, request=httpx.Request("GET", "https://example.org"), response=response
    )
  )
  assert info.category == "http" and info.status == 403 and info.request_id is None
  assert PRIVATE not in str(info)


def test_secondary_index_errors_keep_primary_coverage_counts():
  report = LexicalReport(1)
  report.record(1, "unavailable", "unknown_resolver")
  report.record(1, "failed", "failed", DiagnosticContext("lexical.filename"))
  result = report.build(None, None)
  assert result.failed == 0 and result.unavailable == 1
  assert result.supplementary_failures == 1
  assert result.diagnostic_groups[1].stage == "lexical.filename"
  assert result.diagnostics[0].outcome == "failed"
