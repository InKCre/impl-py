#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

export PDM_IGNORE_ACTIVE_VENV=1 PDM_CHECK_UPDATE=false

require_pdm() {
  if ! command -v pdm >/dev/null; then
    echo "Install Python 3.12 and PDM 2.28.0, then run bash scripts/automation/repository_check.sh prepare ${1:-core}." >&2
    return 1
  fi
}

check_tools() {
  local project="$1"
  shift
  local directory="." selected_python="${PDM_PYTHON:-}"
  if [ "$project" = cli ]; then directory="cli"; fi
  require_pdm "$project"
  if [ -z "$selected_python" ] && [ -f "$directory/.pdm-python" ]; then
    selected_python="$(cat "$directory/.pdm-python")"
  fi
  if [ ! -x "$selected_python" ] || ! pdm run -p "$directory" python -c '
import sys
from importlib.util import find_spec

missing = [name for name in sys.argv[1:] if find_spec(name) is None]
if missing:
    print("Missing project dependencies: " + ", ".join(missing), file=sys.stderr)
    sys.exit(1)
' "$@"; then
    echo "Prepare this worktree with: bash scripts/automation/repository_check.sh prepare $project" >&2
    return 1
  fi
}

case "${1:-}" in
  prepare)
    project="${2:-core}"
    require_pdm "$project"
    case "$project" in
      core) pdm install -G app -G dev --frozen-lockfile ;;
      cli) pdm install -p cli --frozen-lockfile ;;
      *) echo "usage: $0 prepare [core|cli]" >&2; exit 2 ;;
    esac
    ;;
  hook)
    check_tools core "$2"
    pdm run "$3"
    ;;
  cli-tools)
    check_tools cli ruff pyrefly
    ;;
  dev|dev-database)
    command="$1"
    shift
    check_tools core fastapi alembic
    if [ "$command" = dev ]; then
      pdm run python run.py "$@"
    else
      pdm run python scripts/dev_database.py "$@"
    fi
    ;;
  check-scope)
    echo "Offline Core checks: toolchain, format, lint, types, Core wheel and offline tests."
    echo "Additional checks: pdm run check:cli (independent CLI distribution), pdm run check:extension-wheels,"
    echo "pdm run test:database (disposable PostgreSQL) and explicit acceptance scenarios."
    ;;
  database-tests)
    shift
    if [ -z "${INKCRE_TEST_DATABASE_URL:-}" ] || [ -z "${MIGRATION_DATABASE_URL:-}" ]; then
      echo "Set INKCRE_TEST_DATABASE_URL and MIGRATION_DATABASE_URL for the same disposable database." >&2
      echo "See docs/40-deployment/development-environment.md for the isolated acceptance path." >&2
      exit 1
    fi
    pdm run python - <<'PYTHON'
import os
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

for label, variable in (
    ("Runtime database", "INKCRE_TEST_DATABASE_URL"),
    ("Migration database", "MIGRATION_DATABASE_URL"),
):
    try:
        url = make_url(os.environ[variable])
    except (ArgumentError, ValueError):
        raise SystemExit(f"{variable} must be a valid database URL") from None
    print(f"{label} selected by {variable}: host={url.host!r}, port={url.port}, database={url.database!r}")
PYTHON
    pdm run python -m pytest -q -rs -m database "$@"
    ;;
  release-intent)
    arguments=()
    if [[ "${BASE_REVISION:-}" =~ ^[0-9a-f]{40}$ ]] &&
      [ "$BASE_REVISION" != 0000000000000000000000000000000000000000 ]; then
      arguments+=(--base "$BASE_REVISION")
    fi
    if [ "${RELEASE_PR:-false}" = true ]; then arguments+=(--release-pr); fi
    if [ "${MERGED_CHANGE:-false}" = true ]; then arguments+=(--merged); fi
    pdm run check:releases "${arguments[@]}"
    ;;
  extension-wheels)
    projects="$(pdm run python scripts/release.py projects --extensions-only)"
    test -n "$projects"
    build_root="$(mktemp -d "${RUNNER_TEMP:-/tmp}/inkcre-extension-wheels.XXXXXXXX")"
    trap 'rm -rf -- "$build_root"' EXIT
    while IFS= read -r extension; do
      output="$build_root/$extension"
      mkdir -p "$output"
      pdm run python -m build --wheel --no-isolation --outdir "$output" \
        "extensions/$extension"
      wheels=("$output"/*.whl)
      test "${#wheels[@]}" = 1
      test -f "${wheels[0]}"
      pdm run python scripts/extension_distribution.py verify-wheel \
        --project "extensions/$extension" --wheel "${wheels[0]}"
    done <<< "$projects"
    ;;
  *) echo "usage: $0 prepare|hook|cli-tools|dev|dev-database|check-scope|database-tests|release-intent|extension-wheels" >&2; exit 2 ;;
esac
