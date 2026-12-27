import json
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain, count, islice
from pathlib import Path

import click

from .errors import CommandError


def compact(value: object, *, default: Callable[[bytes], object] | None = None) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, default=default
    )


def _preview(value: object) -> tuple[str, bool]:
    """Stop at the first character past the terminal limit, before writing any blobs."""
    if isinstance(value, str):
        return value, False
    binary = False

    def placeholder(data: bytes) -> str:
        nonlocal binary
        binary = True
        return f"<{len(data)} bytes; 完整内容见导出文件>"

    encoder = json.JSONEncoder(ensure_ascii=False, indent=2, default=placeholder)
    text = chain.from_iterable(encoder.iterencode(value))
    preview = "".join(islice(text, 8001))
    return preview, binary


@dataclass
class Output:
    json_mode: bool = False
    directory: Path | None = None

    def emit(self, value: object, *, no_content: bool = False) -> None:
        preview = ""
        entry = self.directory is not None
        if not entry and not self.json_mode:
            preview, binary = _preview(value)
            entry = len(preview) > 8000
            if not entry and not binary:
                if not no_content:
                    click.echo(preview)
                return
        folder: Path | None = None
        numbers = count(1)

        def target(name: str) -> Path:
            nonlocal folder
            if folder is None:
                if self.directory:
                    self.directory.mkdir(parents=True, exist_ok=True)
                folder = Path(tempfile.mkdtemp(prefix="inkcre-", dir=self.directory)).resolve()
            return folder / name

        def attachment(data: bytes) -> dict[str, str]:
            path = target(f"{next(numbers):03}.bin")
            path.write_bytes(data)
            return {"file": path.name if entry else str(path)}

        try:
            if entry:
                if isinstance(value, bytes):
                    path = target("result.bin")
                    path.write_bytes(value)
                elif isinstance(value, str):
                    path = target("result.txt")
                    path.write_text(value, encoding="utf-8")
                else:
                    path = target("result.json")
                    path.write_text(compact(value, default=attachment), encoding="utf-8")
                if preview:
                    click.echo(preview[:2000] + "\n…\n完整结果: " + str(path))
                    return
                value = {"file": str(path)}
            rendered = (
                compact(value, default=attachment)
                if self.json_mode
                else json.dumps(value, ensure_ascii=False, indent=2, default=attachment)
            )
        except OSError as error:
            if folder is None:
                raise
            raise CommandError({"message": str(error), "directory": str(folder)}) from error
        if self.json_mode or not no_content:
            click.echo(rendered)
