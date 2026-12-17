from io import BytesIO
import subprocess
import tarfile

from scripts import dev_database_provider as provider


def test_remote_build_context_carries_the_sdk_and_required_license(tmp_path):
  environment = tmp_path / "compose.env"
  environment.write_text("INKCRE_COMPOSE_PROJECT_NAME='test-context'\n")
  payload = provider._remote_payload(environment, ("__provider-check__",))
  with tarfile.open(fileobj=BytesIO(payload)) as archive:
    names = set(archive.getnames())
  assert "context/inkcre_core/__init__.py" in names
  assert "context/LICENSE" in names


def test_compose_failure_keeps_both_streams_and_redacts_credentials(tmp_path):
  environment = tmp_path / "compose.env"
  environment.write_text("POSTGRES_PASSWORD='test-only-secret'\n")
  error = subprocess.CalledProcessError(
    1,
    ["docker"],
    output=b"Actual build failure: test-only-secret",
    stderr=b"Compose warning",
  )
  diagnostic = str(
    provider._compose_failure(
      error, environment, provider.DatabaseProvider(kind="ssh", target="test-host")
    )
  )
  assert "Compose warning" in diagnostic
  assert "Actual build failure" in diagnostic
  assert "test-only-secret" not in diagnostic
  assert "[REDACTED]" in diagnostic


def test_provider_selection_reports_only_selected_configuration_sources(
  tmp_path, monkeypatch
):
  base = tmp_path / "svc.json"
  override = tmp_path / "svc.local.json"
  base.write_text('{"schema_version": 5}')
  override.write_text(
    '{"schema_version": 5, "dev": {"resources": {"database": {"actions": '
    '{"ensure": {"env": {"INKCRE_DATABASE_PROVIDER": "ssh", '
    '"INKCRE_DATABASE_SSH_TARGET": "test-ssh", "INKCRE_UNUSED": "sensitive"}}}}}}}'
  )
  monkeypatch.setattr(provider, "BASE_CONFIG", base)
  monkeypatch.setattr(provider, "LOCAL_CONFIG", override)
  monkeypatch.setenv("INKCRE_DATABASE_SSH_DOCKER_BIN", "test Docker")
  for key in (
    "INKCRE_DATABASE_PROVIDER",
    "INKCRE_DATABASE_SSH_TARGET",
    "INKCRE_DATABASE_SSH_FORWARD_HOST",
  ):
    monkeypatch.delenv(key, raising=False)

  selection, sources = provider.resolve_database_provider()
  assert selection.kind == "ssh"
  assert selection.target == "test-ssh"
  assert selection.docker_bin == "test Docker"
  assert sources == {
    "INKCRE_DATABASE_PROVIDER": "svc.local.json",
    "INKCRE_DATABASE_SSH_TARGET": "svc.local.json",
    "INKCRE_DATABASE_SSH_DOCKER_BIN": "process environment",
    "INKCRE_DATABASE_SSH_FORWARD_HOST": "default",
  }

  monkeypatch.setenv("INKCRE_DATABASE_PROVIDER", "local")
  selection, sources = provider.resolve_database_provider()
  assert selection == provider.DatabaseProvider(kind="local")
  assert sources == {"INKCRE_DATABASE_PROVIDER": "process environment"}
