import base64
import json
from urllib.parse import quote
import zlib
from unittest.mock import AsyncMock

import pytest

from inkcre_core.business.info_base.resolver import FileResolver, TextResolver
from inkcre_core.business.info_base.resolver import document_text
from inkcre_core.schemas.info_base.block import BlockModel, FileMetadata


@pytest.mark.parametrize("resolver", [FileResolver, TextResolver])
def test_notebook_only_projects_source_and_readable_outputs(
  async_runner, monkeypatch, resolver
):
  cell = {
    "source": ["print('星", "云')"],
    "outputs": [
      {"text": "进度"},
      {"data": {"text/plain": ["星云"], "image/png": "binary", "text/html": "alternate"}},
      {"data": {"text/html": "<p>结果</p><script>hidden</script>"}},
      {"traceback": ["error", "detail"]},
    ],
  }
  raw = json.dumps({"cells": [cell], "nbformat": 4}).encode()
  metadata = FileMetadata(filename="实验.IPYNB", media_type="application/octet-stream")
  block = BlockModel(
    id=1, resolver=resolver.__rsotype__, storage=2, content=metadata.wrap("ref")
  )
  monkeypatch.setattr(BlockModel, "get_hydrated_content", AsyncMock(return_value=raw))
  instance = resolver(block)
  projection = async_runner.run(instance.get_text(context="lexical"))
  assert projection.endswith("print('星云')\n进度\n星云\n结果\nerror\ndetail")
  assert async_runner.run(instance.get_raw_content()) == raw


def test_drawio_projects_compressed_and_inline_page_labels(async_runner, monkeypatch):
  model = (
    '<mxGraphModel><root><mxCell value="&lt;b&gt;阶段&lt;/b&gt;" style="payload"/>'
    '<object label="归档"/></root></mxGraphModel>'
  )
  encoded = base64.b64encode(zlib.compress(quote(model).encode(), wbits=-15)).decode()
  source = (
    f'<mxfile><diagram name="一">{encoded}</diagram>'
    f'<diagram name="二">{model}</diagram></mxfile>'
  )
  project = document_text.lexical_document_text
  assert (
    async_runner.run(project("流程.drawio", source)) == "一\n阶段\n归档\n二\n阶段\n归档"
  )
  monkeypatch.setattr(document_text, "_MAX_INFLATED_BYTES", 8)
  assert async_runner.run(project("流程.drawio", source)) == source


@pytest.mark.parametrize(
  ("name", "text"),
  [
    ("x.ipynb", "ordinary text"),
    ("x.ipynb", '{"nbformat": 4, "cells": [null]}'),
    ("x.json", '{"nbformat": 4, "cells": []}'),
    ("x.drawio", "<mxfile>"),
    ("x.drawio", "<mxfile><diagram>broken</diagram></mxfile>"),
    ("x.csv", "area,amount\nexample,123"),
  ],
)
def test_ordinary_or_mislabeled_text_stays_searchable(async_runner, name, text):
  assert async_runner.run(document_text.lexical_document_text(name, text)) == text
