from urllib.parse import quote

import fastapi

from app.business.downloads import DOWNLOAD_PATH, DOWNLOADS

ROUTER = fastapi.APIRouter()


@ROUTER.api_route(DOWNLOAD_PATH, methods=["GET", "HEAD"], include_in_schema=False)
async def download(file: str = "") -> fastapi.Response:
  """Serve a published file. The token in the link replaces a Peer login."""
  found = DOWNLOADS.get(file)
  if found is None:
    return fastapi.Response(status_code=404)
  filename = quote(found.filename, safe="")
  return fastapi.Response(
    found.body,
    media_type=found.media_type,
    headers={
      "Content-Disposition": f"attachment; filename*=utf-8''{filename}",
      "Cache-Control": "private, no-store",
      "Referrer-Policy": "no-referrer",
      "X-Content-Type-Options": "nosniff",
    },
  )
