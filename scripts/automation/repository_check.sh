#!/usr/bin/env bash

# shellcheck source=scripts/automation/_common.sh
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
    echo "pdm run test:database --isolated, pdm run test:mail, pdm run test:accounting and explicit acceptance scenarios."
    echo "See docs/40-deployment/development-environment.md for prerequisites and optional services."
    ;;
  database-tests)
    shift
    pdm run test:database "$@"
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
