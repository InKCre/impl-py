#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

case "${1:-}" in
  database-tests)
    shift
    require_env INKCRE_TEST_DATABASE_URL
    require_env MIGRATION_DATABASE_URL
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
  *) echo "usage: $0 database-tests|release-intent|extension-wheels" >&2; exit 2 ;;
esac
