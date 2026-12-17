#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

case "${1:-}" in
  select)
    require_env EVENT_NAME
    if [ "$EVENT_NAME" = workflow_dispatch ]; then
      version="$(python3 -c 'import tomllib; print(tomllib.load(open("cli/pyproject.toml", "rb"))["project"]["version"])')"
      if [ "$version" = 0.0.0 ]; then
        echo "CLI 尚未经过 Release PR 准备，不能发布开发版本。" >&2
        exit 1
      fi
      selected=true
    else
      require_env BEFORE_SHA
      if [ "$BEFORE_SHA" = 0000000000000000000000000000000000000000 ]; then
        selected=false
      else
        selected="$(python3 scripts/release.py version-changed --project cli --base "$BEFORE_SHA")"
      fi
    fi
    emit_output selected "$selected"
    ;;
  check|check-build)
    bash scripts/automation/repository_check.sh cli-tools
    export PDM_IGNORE_ACTIVE_VENV=1 PDM_CHECK_UPDATE=false
    pdm lock -p cli --check
    pdm run -p cli check
    if [ "$1" = check-build ]; then pdm build -p cli; fi
    ;;
  publish)
    pdm publish -p cli --no-build --skip-existing
    ;;
  *) echo "unknown CLI publication command: ${1:-}" >&2; exit 2 ;;
esac
