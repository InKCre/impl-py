from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app import request_validation
from extensions.twitter.archive_http import router


def test_rejected_archive_reports_schema_path_without_input(monkeypatch):
  events = []
  monkeypatch.setattr(
    request_validation, "emit_event", lambda name, fields: events.append((name, fields))
  )
  app = FastAPI(
    exception_handlers={RequestValidationError: request_validation.validation_failure}
  )
  app.include_router(router, prefix="/twitter/x-monkey")
  with TestClient(app) as client:
    for body, reason, code in [
      ({"merge": "private"}, "body.merge", "literal_error"),
      ({"private": "private"}, "body.*", "extra_forbidden"),
      ({"posts": [{"id": "private"}]}, "body.posts[].id", "string_pattern_mismatch"),
    ]:
      res = client.post("/twitter/x-monkey/api/v1/archive/submit", json=body)
      assert res.status_code == 422
      assert res.json()["detail"][0]["type"] == code
      name, fields = events[-1]
      assert name == "http.validation_failed"
      assert fields["reason"] == reason and fields["error.type"] == code
      assert fields["inkcre.validation.count"] == len(res.json()["detail"])
      assert "private" not in str(events)
