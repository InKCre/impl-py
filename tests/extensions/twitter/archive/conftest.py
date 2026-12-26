import json
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def full_archive() -> dict[str, Any]:
  fixture_path = Path(__file__).parent / "fixtures" / "native_archive.json"
  return json.loads(fixture_path.read_text(encoding="utf-8"))
