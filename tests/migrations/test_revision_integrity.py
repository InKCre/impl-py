"""A rejected local migration must remain editable without rewriting protected history."""

import pytest

from scripts import check_migration_history as history


def test_record_accepts_only_a_continuation_of_the_reviewed_files(tmp_path, monkeypatch):
  monkeypatch.setattr(history, "PROJECT_ROOT", tmp_path)
  (tmp_path / "alembic.ini").write_text(
    "[alembic]\nscript_location = %(here)s/migrations\n"
  )
  versions = tmp_path / "migrations/versions"
  versions.mkdir(parents=True)
  (versions / "first.py").write_text("revision = 'a'\ndown_revision = None\n")
  manifest = versions.parent / "revision-integrity.json"
  original = '{"format": 1, "revisions": {}}'
  manifest.write_text(original)

  second = versions / "second.py"
  second.write_text("revision = 'b'\ndown_revision = 'z'\n")
  with pytest.raises(ValueError):
    history.check(record=True, base_ref=None)
  assert manifest.read_text() == original

  second.write_text("revision = 'b'\ndown_revision = 'a'\n")
  history.check(record=True, base_ref=None)
  accepted = manifest.read_bytes()
  history.check(record=False, base_ref=None)
  second.write_text(second.read_text() + "# edited\n")
  with pytest.raises(ValueError, match="second.py"):
    history.check(record=True, base_ref=None)
  assert manifest.read_bytes() == accepted
