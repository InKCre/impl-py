from pathlib import Path
import tomllib

CORE_VERSION = "0.3.25"
APPLICATION_VERSION = tomllib.loads(
  (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
)["project"]["version"]

# Only audited decoder hooks can run without activating their distribution.
# A Block's resolver string never supplies an import path.
REVIEWED_READERS: dict[str, set[str]] = {
  "inkcre/accounting": {"0.3.0", "0.6.0"},
  "inkcre/bilibili": {"0.1.0", "0.2.0"},
  "inkcre/caldav": {"0.5.1", "0.7.0"},
  "inkcre/github": {"0.3.2", "0.4.0"},
  "inkcre/learn-english": {"0.2.1"},
  "inkcre/local-files": {"0.3.0", "0.3.1"},
  "inkcre/mail": {"0.4.0", "0.8.5", "0.9.1", "0.10.2"},
  "inkcre/memos": {"0.4.1", "0.4.4", "0.4.5"},
  "inkcre/people": {"0.1.0"},
  "inkcre/rss": {"0.3.0", "0.3.1"},
  "inkcre/telegram": {"0.4.0", "0.4.3"},
  "inkcre/twitter": {"0.8.0", "0.9.0", "0.9.3"},
  "inkcre/webdav": {"0.1.0"},
}
