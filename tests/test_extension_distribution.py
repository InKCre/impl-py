import json
import sys
import zipfile

import pytest

from scripts.extension_distribution import ENTRY_POINT_GROUP, main


SOURCE_REVISION = "a" * 40
BUILD_ID = "12345"
REPOSITORY = "https://github.com/InKCre/impl-py"


@pytest.fixture
def producer(tmp_path):
  root = tmp_path / "extension"
  root.mkdir()
  project = root / "pyproject.toml"
  project.write_text(
    """
[project]
name = "inkcre-example"
version = "1.2.3"
dependencies = []

[project.entry-points."inkcre.core.extensions"]
example = "extensions.example:ExampleExtension"

[tool.inkcre-extension]
name = "inkcre/example"
host-sdk = "core-py"
host-sdk-version = ">=0.3.0 <0.4.0"
""",
    encoding="utf-8",
  )
  return project


def _invoke(monkeypatch, producer, command, *options):
  monkeypatch.setattr(
    sys,
    "argv",
    [
      "extension_distribution.py",
      command,
      "--project",
      str(producer.parent),
      "--source-revision",
      SOURCE_REVISION,
      "--build-id",
      BUILD_ID,
      *options,
    ],
  )
  return main()


def test_verify_wheel_without_registry_nickname(producer, monkeypatch):
  wheel = producer.parent / "inkcre_example-1.2.3-py3-none-any.whl"
  with zipfile.ZipFile(wheel, "w") as archive:
    archive.writestr(
      "inkcre_example-1.2.3.dist-info/METADATA",
      "Metadata-Version: 2.4\nName: inkcre-example\nVersion: 1.2.3\n",
    )
    archive.writestr(
      "inkcre_example-1.2.3.dist-info/entry_points.txt",
      f"[{ENTRY_POINT_GROUP}]\nexample = extensions.example:ExampleExtension\n",
    )
  monkeypatch.setattr(
    sys,
    "argv",
    [
      "extension_distribution.py",
      "verify-wheel",
      "--project",
      str(producer.parent),
      "--wheel",
      str(wheel),
    ],
  )
  assert main() == 0


def test_forge_candidate_metadata_does_not_require_registry_fields(
  producer, monkeypatch, capsys
):
  assert _invoke(monkeypatch, producer, "forge-metadata") == 0
  assert json.loads(capsys.readouterr().out) == {
    "coordinate": "inkcre/example",
    "distribution": "python",
    "version": "1.2.3",
    "host_sdk": "core-py",
    "host_sdk_version": ">=0.3.0 <0.4.0",
    "source_revision": SOURCE_REVISION,
    "build_id": BUILD_ID,
  }


def test_registry_request_requires_nickname_and_preserves_legacy_payload(
  producer, monkeypatch, capsys
):
  with pytest.raises(ValueError, match=r"nickname for Registry metadata"):
    _invoke(monkeypatch, producer, "metadata", "--source-repository", REPOSITORY)

  with producer.open("a", encoding="utf-8") as config:
    config.write('nickname = "Example"\n')
  assert _invoke(monkeypatch, producer, "metadata", "--source-repository", REPOSITORY) == 0
  assert json.loads(capsys.readouterr().out) == {
    "coordinate": "inkcre/example",
    "distribution": "python",
    "version": "1.2.3",
    "project": "inkcre-example",
    "prepare": {
      "nickname": "Example",
      "version": "1.2.3",
      "python": {
        "project": "inkcre-example",
        "host_sdk": "core-py",
        "host_sdk_version": ">=0.3.0 <0.4.0",
        "entry_point": {
          "group": ENTRY_POINT_GROUP,
          "name": "example",
          "object": "extensions.example:ExampleExtension",
        },
        "source_repository": REPOSITORY,
        "source_revision": SOURCE_REVISION,
        "build_id": BUILD_ID,
      },
    },
  }
