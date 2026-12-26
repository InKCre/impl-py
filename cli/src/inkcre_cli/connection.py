import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, JsonValue, ValidationError

from .errors import CommandError


class Connection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: HttpUrl
    jwt_secret: str = Field(min_length=1)


class Connections(BaseModel):
    model_config = ConfigDict(extra="allow")

    default: str | None = None
    # A damaged or newer entry must remain replaceable without rewriting its siblings.
    connections: dict[str, JsonValue] = Field(default_factory=dict)


def file_path(override: Path | None) -> Path:
    configured = override or os.environ.get("INKCRE_CLI_CONNECTIONS_FILE")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".inkcre/cli/connections.json"
    )


def load(path: Path) -> Connections:
    return Connections.model_validate_json(path.read_bytes()) if path.exists() else Connections()


def save(path: Path, data: Connections) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, delete=False, encoding="utf-8"
    ) as out:
        temporary = Path(out.name)
        try:
            json.dump(data.model_dump(mode="json"), out, ensure_ascii=False, separators=(",", ":"))
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def require_name(data: Connections, selected: str | None) -> str:
    if selected is None or selected not in data.connections:
        raise CommandError(
            {
                "connection": selected,
                "available": sorted(data.connections),
                "message": "请选择已保存的连接",
            },
            exit_code=2,
        )
    return selected


def select(data: Connections, name: str | None) -> tuple[str, Connection]:
    selected = require_name(data, name or os.environ.get("INKCRE_CLI_CONNECTION") or data.default)
    return selected, Connection.model_validate(data.connections[selected])


def address(value: JsonValue) -> str | None:
    try:
        return str(Connection.model_validate(value).base_url)
    except ValidationError:
        return None
