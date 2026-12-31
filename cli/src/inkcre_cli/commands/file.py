from pathlib import Path

import click
import httpx

from ..command import Command, Invocation, common
from ..errors import CommandError


@click.command(cls=Command)
@common
@click.argument("files", nargs=-1, required=True, type=click.Path(path_type=Path))
def upload(inv: Invocation, files: tuple[Path, ...]) -> None:
    """上传本机文件，逐项返回 Core 文件块 ID。"""
    client = inv.client
    results = []
    for path in files:
        try:
            with path.open("rb") as stream:
                result = client.request(
                    "POST",
                    "/files",
                    params={"filename": path.name},
                    content=iter(lambda: stream.read(64 * 1024), b""),
                )
        except CommandError as error:
            results.append({"path": str(path), "error": error.as_dict()})
        except (OSError, httpx.RequestError) as error:
            results.append({"path": str(path), "error": {"detail": str(error)}})
        else:
            results.append({"path": str(path), **result})
    inv.show(results, partial_failure=any("error" in row for row in results))
