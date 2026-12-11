import json
import os
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
os.environ.setdefault("INKCRE_ENV_FILE", "")
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://openapi@127.0.0.1:1/openapi")
os.environ.setdefault("JWT_SECRET", "openapi-generation-without-runtime-credentials")

from fastapi.openapi.utils import get_openapi
from run import api_app

openapi_schema = get_openapi(
  title=api_app.title,
  version=api_app.version,
  description=api_app.description,
  routes=api_app.routes,
)
with (REPOSITORY_ROOT / "contracts/http/openapi.json").open("w", encoding="utf-8") as f:
  json.dump(openapi_schema, f, indent=2, ensure_ascii=False)
print("OpenAPI schema generated successfully")
