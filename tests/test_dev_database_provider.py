from pathlib import Path
import json
import subprocess

import pytest

from scripts import dev_database
from scripts import dev_database_provider as provider


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
  for key in (
    "SVC_SERVICE_NAME",
    "INKCRE_DATABASE_PROVIDER",
    "INKCRE_DATABASE_SSH_TARGET",
    "INKCRE_DATABASE_SSH_DOCKER_BIN",
    "INKCRE_DATABASE_SSH_FORWARD_HOST",
  ):
    monkeypatch.delenv(key, raising=False)


def test_destructive_commands_require_the_selected_instance_and_daemon(
  tmp_path, monkeypatch, capsys
):
  instance = "0123456789abcdef"
  monkeypatch.setattr(dev_database, "PROJECT_ROOT", tmp_path)
  monkeypatch.setenv("INKCRE_DATABASE_PROVIDER", "local")
  directory = dev_database._runtime_directory(instance)
  directory.mkdir(parents=True)
  record = {
    "format": 1,
    "identity": instance,
    "profile": "development",
    "owner_repository": dev_database.OWNER_REPOSITORY,
    "project": dev_database._project_name(instance),
    "provider": {"kind": "local"},
    "docker": {"daemon_id": "original"},
    "tunnel": {},
  }
  path = directory / "runtime.json"
  path.write_text(json.dumps(record))
  current = provider.ProviderDiagnostics("local", "28", "2", "other", "local")
  monkeypatch.setattr(dev_database, "diagnose_database_provider", lambda _: current)
  monkeypatch.setattr(provider.ComposeProject, "run", lambda *_: pytest.fail("ran Compose"))

  monkeypatch.setattr(
    dev_database, "_svc_instance", lambda: pytest.fail("fell back to SVC")
  )
  for command in ("stop", "reset"):
    assert dev_database.main([command, "", "--yes"]) == 1
    assert "runtime identity" in capsys.readouterr().err
    assert dev_database.main([command, instance, "--yes"]) == 1
    assert "Docker daemon" in capsys.readouterr().err
  assert json.loads(path.read_text()) == record


def test_dev_build_only_sends_fingerprinted_sources(tmp_path, monkeypatch):
  worktree = tmp_path / "repo"
  worktree.mkdir()
  for module in (dev_database, provider):
    monkeypatch.setattr(module, "PROJECT_ROOT", worktree)
  monkeypatch.setattr(provider, "BUILD_CONTEXT_PATHS", (Path("app"),))
  (worktree / "docker-compose.yml").touch()
  app = worktree / "app"
  app.mkdir()
  (app / "main.py").write_text("print(1)")
  secret = worktree / ".env"
  secret.write_text("private")
  (app / "other.py").symlink_to(secret)
  (app / ".env").write_text("private")
  stage = tmp_path / "build"
  before = dev_database._source_fingerprint(stage)
  assert (stage / "app/main.py").read_text() == "print(1)"
  assert not any(
    path.read_text() == "private" for path in stage.rglob("*") if path.is_file()
  )
  secret.write_text("updated")
  assert before == dev_database._source_fingerprint()
  (app / "main.py").write_text("print(2)")
  assert before != dev_database._source_fingerprint()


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


def test_provider_selection_reads_local_env_and_inherits_main_worktree(
  tmp_path, monkeypatch
):
  main_root = tmp_path / "main"
  worktree_root = tmp_path / "worktree"
  main_root.mkdir()
  worktree_root.mkdir()
  base = worktree_root / "svc.json"
  base.write_text('{"schema_version": 6}')
  (main_root / ".svc.env.local").write_text(
    "# Shared machine-local Docker provider\n"
    "INKCRE_DATABASE_PROVIDER=ssh\n"
    "INKCRE_DATABASE_SSH_TARGET=main-ssh\n"
    "INKCRE_UNUSED=sensitive\n"
  )
  worktree_env = worktree_root / ".svc.env.local"
  worktree_env.write_text('export INKCRE_DATABASE_SSH_TARGET="worktree-ssh" # override\n')

  monkeypatch.setattr(provider, "BASE_CONFIG", base)
  monkeypatch.setattr(provider, "LOCAL_ENV_FILE", worktree_env)
  monkeypatch.setattr(provider, "LOCAL_CONFIG", worktree_root / "svc.local.json")
  monkeypatch.setattr(provider, "_main_worktree_root", lambda _root: main_root)
  _clear_provider_env(monkeypatch)
  monkeypatch.setenv("INKCRE_DATABASE_SSH_DOCKER_BIN", "test Docker")

  with pytest.raises(ValueError, match="INKCRE_DATABASE_SSH_DOCKER_BIN"):
    provider.resolve_database_provider()
  monkeypatch.setenv("INKCRE_DATABASE_SSH_DOCKER_BIN", "docker")
  selection, sources = provider.resolve_database_provider()
  assert selection.kind == "ssh"
  assert selection.target == "worktree-ssh"
  assert selection.docker_bin == "docker"
  assert sources == {
    "INKCRE_DATABASE_PROVIDER": "main worktree .svc.env.local",
    "INKCRE_DATABASE_SSH_TARGET": ".svc.env.local",
    "INKCRE_DATABASE_SSH_DOCKER_BIN": "process environment",
    "INKCRE_DATABASE_SSH_FORWARD_HOST": "default",
  }

  # Clearing this setting must not silently reconnect to the other worktree's host.
  worktree_env.write_text("INKCRE_DATABASE_SSH_TARGET= # choose a different target\n")
  with pytest.raises(ValueError, match="INKCRE_DATABASE_SSH_TARGET"):
    provider.resolve_database_provider()
  monkeypatch.setenv("INKCRE_DATABASE_PROVIDER", "local")
  selection, sources = provider.resolve_database_provider()
  assert selection == provider.DatabaseProvider(kind="local")
  assert sources == {"INKCRE_DATABASE_PROVIDER": "process environment"}


def test_provider_selection_keeps_legacy_svc_local_json_fallback(tmp_path, monkeypatch):
  base = tmp_path / "svc.json"
  override = tmp_path / "svc.local.json"
  base.write_text('{"schema_version": 6}')
  override.write_text(
    '{"schema_version": 5, "dev": {"resources": {"database": {"actions": '
    '{"ensure": {"env": {"INKCRE_DATABASE_PROVIDER": "ssh", '
    '"INKCRE_DATABASE_SSH_TARGET": "legacy-ssh"}}}}}}}'
  )
  monkeypatch.setattr(provider, "BASE_CONFIG", base)
  monkeypatch.setattr(provider, "LOCAL_ENV_FILE", tmp_path / ".svc.env.local")
  monkeypatch.setattr(provider, "LOCAL_CONFIG", override)
  monkeypatch.setattr(provider, "_main_worktree_root", lambda _root: None)
  _clear_provider_env(monkeypatch)

  selection, sources = provider.resolve_database_provider()
  assert selection == provider.DatabaseProvider(
    kind="ssh",
    target="legacy-ssh",
    docker_bin="docker",
    forward_host="127.0.0.1",
  )
  assert sources == {
    "INKCRE_DATABASE_PROVIDER": "svc.local.json",
    "INKCRE_DATABASE_SSH_TARGET": "svc.local.json",
    "INKCRE_DATABASE_SSH_DOCKER_BIN": "default",
    "INKCRE_DATABASE_SSH_FORWARD_HOST": "default",
  }


def test_svc_instance_accepts_svc_status_exit_0_and_3(monkeypatch):
  for exit_code in (0, 3):
    monkeypatch.setattr(
      dev_database.subprocess,
      "run",
      lambda *_args, code=exit_code, **_kwargs: subprocess.CompletedProcess(
        args=("svc", "status"),
        returncode=code,
        stdout='{"workspace": {"instance": "0123456789abcdef"}}',
        stderr="",
      ),
    )
    assert dev_database._svc_instance() == "0123456789abcdef"


def test_migration_uses_the_selected_file_even_when_default_has_an_owner_url(
  tmp_path, monkeypatch
):
  from app.settings import get_settings
  from migrations.settings import get_migration_database_url

  monkeypatch.chdir(tmp_path)
  monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
  monkeypatch.setenv("DATABASE_URL", "postgres://localhost/runtime")
  (tmp_path / ".env").write_text("MIGRATION_DATABASE_URL=postgres://localhost/other")
  (tmp_path / "chosen").write_text(
    "MIGRATION_DATABASE_URL=postgresql+psycopg2://localhost/owner"
  )

  monkeypatch.setenv("INKCRE_ENV_FILE", "chosen")
  assert get_migration_database_url() == "postgresql+psycopg://localhost/owner"
  monkeypatch.setenv("INKCRE_ENV_FILE", "")
  assert (
    get_migration_database_url()
    == get_settings().database_url
    == "postgresql+psycopg://localhost/runtime"
  )
