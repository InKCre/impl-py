#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

case "${1:-}" in
  validate-heroku)
    if [ "${GITHUB_REF_TYPE:-}" != branch ]; then
      echo "Self-host deployment must be dispatched from a branch" >&2
      exit 1
    fi
    for name in CORE_DATABASE_PASSWORD DATABASE_MAINTENANCE_CONFIRMED HEROKU_API_KEY \
      HEROKU_APP_PREFIX JWT_SECRET NEON_API_KEY NEON_PROJECT_ID \
      POSTGREST_DATABASE_PASSWORD; do require_env "$name"; done
    if [ "$DATABASE_MAINTENANCE_CONFIRMED" != true ]; then
      echo "Confirm the target Neon branch is empty or existing writers are stopped and its data is backed up" >&2
      exit 1
    fi
    [[ "$HEROKU_APP_PREFIX" =~ ^[a-z][a-z0-9-]{1,16}[a-z0-9]$ ]]
    test "${#JWT_SECRET}" -ge 32
    test "${#CORE_DATABASE_PASSWORD}" -ge 32
    test "${#POSTGREST_DATABASE_PASSWORD}" -ge 32
    emit_output app_name "$HEROKU_APP_PREFIX-core"
    emit_output deployment_profile "core-py.heroku-neon.v1:$NEON_PROJECT_ID"
    emit_output postgrest_app_name "$HEROKU_APP_PREFIX-postgrest"
    ;;
  resolve-neon)
    for name in NEON_API_KEY NEON_PROJECT_ID; do require_env "$name"; done
    cli=(npx --yes neonctl@2.36.0)
    branches_json="$("${cli[@]}" branches list --project-id "$NEON_PROJECT_ID" \
      --output json --no-analytics --no-color)"
    matches="$(jq -c '[.[] | select(.default == true)]' <<<"$branches_json")"
    test "$(jq 'length' <<<"$matches")" = 1
    branch_id="$(jq -r '.[0].id' <<<"$matches")"
    source_database_url="$("${cli[@]}" connection-string "$branch_id" \
      --project-id "$NEON_PROJECT_ID" --role-name neondb_owner \
      --database-name neondb --pooled --no-color)"
    migration_database_url="$("${cli[@]}" connection-string "$branch_id" \
      --project-id "$NEON_PROJECT_ID" --role-name neondb_owner \
      --database-name neondb --no-pooled --no-color)"
    mask_value "$source_database_url"
    mask_value "$migration_database_url"
    emit_output source_database_url "$source_database_url"
    emit_output migration_database_url "$migration_database_url"
    ;;
  *)
    echo "usage: $0 validate-heroku|resolve-neon" >&2
    exit 2
    ;;
esac
