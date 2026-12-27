"""The GitHub Release transport stages only its exact native wheel."""

from functools import partial
import hashlib
from io import BytesIO
import json
from zipfile import ZipFile

import httpx
import pytest

from app.business.extension import github_release
from tests.extension_releases import release, install_release, installed_record
from app.business.extension.errors import ExtensionAcquisitionError


REPOSITORY = "https://github.com/publisher/extensions"
TAG = "inkcre-ext/publisher/sample/python/v1.2.3"
FILENAME = "inkcre_ext_sample-1.2.3-py3-none-any.whl"


@pytest.mark.parametrize(
  ("scheme", "valid_digest", "error"),
  [("https", True, None), ("https", False, "SHA-256"), ("http", True, "HTTPS")],
)
def test_stage_release_checks_exact_wheel_and_github_digest(
  monkeypatch: pytest.MonkeyPatch,
  extension_site,
  scheme: str,
  valid_digest: bool,
  error: str | None,
) -> None:
  asset_url = f"{scheme}://github.com/publisher/renamed/releases/download/{TAG}/{FILENAME}"
  sample = release("publisher/sample", "1.2.3")
  record = installed_record(sample)
  manifest = {
    "schema_version": 1,
    "source_path": ".",
    "host_sdk": record.host_sdk.name,
    "host_sdk_version": record.host_sdk.version,
  }
  archive = BytesIO()
  with ZipFile(archive, "w") as wheel:
    wheel.writestr(
      "inkcre_ext_sample-1.2.3.dist-info/inkcre-extension.json", record.model_dump_json()
    )
  wheel_bytes = archive.getvalue()
  digest = hashlib.sha256(wheel_bytes).hexdigest() if valid_digest else "0" * 64
  requests: list[str] = []

  def handle(request: httpx.Request) -> httpx.Response:
    requests.append(str(request.url))
    if request.url.host == "api.github.com":
      assert request.url.raw_path == (
        b"/repos/publisher/extensions/releases/tags/"
        b"inkcre-ext%2Fpublisher%2Fsample%2Fpython%2Fv1.2.3"
      )
      return httpx.Response(
        json={
          "tag_name": TAG,
          "body": f"Release notes\n\n<!-- inkcre-release\n{json.dumps(manifest)}\n-->",
          "draft": False,
          "assets": [
            {"name": "legacy-manifest.json", "browser_download_url": f"{asset_url}.json"},
            {
              "name": FILENAME,
              "browser_download_url": asset_url,
              "digest": f"sha256:{digest}",
            },
          ],
        },
        status_code=200,
      )
    assert str(request.url) == asset_url
    return httpx.Response(200, content=wheel_bytes)

  monkeypatch.setattr(
    github_release.httpx,
    "Client",
    partial(httpx.Client, transport=httpx.MockTransport(handle)),
  )
  if error is None:
    descriptor, wheel = github_release.stage_github_distribution(
      REPOSITORY, "publisher/sample", "1.2.3", extension_site, installed=None
    )
    assert descriptor.python is not None
    assert descriptor.python.project == "inkcre-ext-sample"
    assert wheel is not None and wheel.read_bytes() == wheel_bytes
    metadata = {
      "url": wheel.as_uri(),
      "archive_info": {"hashes": {"sha256": digest}},
    }
    installed = install_release(extension_site, sample, metadata)
    assert github_release.installed_from_repository(installed, REPOSITORY)
    assert not github_release.installed_from_repository(
      installed, "https://github.com/other/extensions"
    )
  else:
    with pytest.raises(ExtensionAcquisitionError, match=error):
      github_release.stage_github_distribution(
        REPOSITORY, "publisher/sample", "1.2.3", extension_site, installed=None
      )
  assert len(requests) == (2 if scheme == "https" else 1)
