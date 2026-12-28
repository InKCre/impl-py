"""Opt-in public GnuCash reference books and an annual HTTP round trip."""

import asyncio
from hashlib import sha256
import os
from pathlib import Path

import httpx
import pytest

pytest.register_assert_rewrite("scripts.accounting.verify_http")


REVISION = "14043b80008a61e11ab630cadcbba28b157776b9"
SOURCE = f"https://raw.githubusercontent.com/Gnucash/gnucash/{REVISION}/"
SAMPLES = (
  (
    "doc/examples/reg_doc_example.gnucash",
    "92c68ea463f2bba2325b40cfc2762c18db559bf7ba6a9236b5bd96378eccf395",
  ),
  (
    "libgnucash/backend/xml/test/test-files/load-save/sample1.gnucash",
    "957f7dbc88795f09a47dd3ec1735c84610318f08177c52b2b515f444407af6ec",
  ),
  (
    "libgnucash/backend/xml/test/test-files/xml-contents/xml-datafile.gnucash",
    "1175b56eb9d89ab1c20a5ebc384e7ddbd9040ee31b373aad7e4fbaa434b80099",
  ),
)


@pytest.mark.database
async def test_public_books_and_annual_ledger(accounting, job_execution, tmp_path):
  from scripts.accounting.verify_http import verify

  local = os.getenv("INKCRE_TEST_GNUCASH_DIR")
  async with httpx.AsyncClient(base_url=SOURCE, timeout=30, trust_env=False) as client:
    for path, digest in SAMPLES:
      sample = tmp_path / Path(path).name
      if local:
        raw = (Path(local) / sample.name).read_bytes()
      else:
        raw = (await client.get(path)).raise_for_status().content
      assert sha256(raw).hexdigest() == digest, f"Unexpected GnuCash sample: {sample.name}"
      sample.write_bytes(raw)

  await asyncio.to_thread(verify, accounting.origin, tmp_path)
