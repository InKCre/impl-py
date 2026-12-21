#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

neon_get() {
  if ! curl --fail --silent --show-error --max-time 30 \
    --header "Authorization: Bearer $NEON_API_KEY" \
    --header 'Accept: application/json' "$1"; then
    printf 'Could not read Neon state at %s; check the HTTP error and project access.\n' "$1" >&2
    return 1
  fi
}

neon_write() (
  local method="$1" url="$2" body="$3" action="$4" response_file http_status provider_error
  response_file="$(mktemp)" || exit 1
  trap 'rm -f "$response_file"' EXIT
  if ! http_status="$(curl --silent --show-error --max-time 30 --output "$response_file" \
    --write-out '%{http_code}' --request "$method" \
    --header "Authorization: Bearer $NEON_API_KEY" \
    --header 'Accept: application/json' \
    --header 'Content-Type: application/json' --data "$body" "$url")"; then
    printf 'Neon %s request outcome is unknown; inspect the branch state before retrying.\n' "$action" >&2
    exit 1
  fi
  case "$http_status" in
    2[0-9][0-9]) cat "$response_file" ;;
    *)
      provider_error="$(jq -r '
        [
          (.code // .error.code // empty | tostring),
          (.message // .error.message // .detail // .error // "no provider message"
           | if type == "string" then . else tojson end)
        ]
        | map(select(length > 0) | gsub("[\\r\\n\\t]"; " ") | .[0:500])
        | join(": ")
      ' "$response_file" 2>/dev/null || printf 'non-JSON error response')"
      printf 'Neon %s request returned HTTP %s: %s\n' "$action" "$http_status" "$provider_error" >&2
      case "$http_status" in
        401|403) echo 'Check that the Neon API key can modify branches in this project.' >&2 ;;
        5[0-9][0-9]) echo 'The write outcome is unknown; inspect the branch state before retrying.' >&2 ;;
      esac
      exit 1
      ;;
  esac
)

list_neon_branches() {
  local url="$1/branches?limit=100" page cursor="" next
  while :; do
    page="$(neon_get "$url")"
    jq -ce '.branches | arrays' <<<"$page"
    next="$(jq -er '(.pagination.next // "") | strings | @uri' <<<"$page")"
    [ -n "$next" ] || break
    if [ "$next" = "$cursor" ]; then
      echo 'Neon repeated its branch pagination cursor; the inventory is incomplete.' >&2
      return 1
    fi
    cursor="$next"
    url="$1/branches?limit=100&cursor=$cursor"
  done
}

wait_for_neon_operations() {
  local api="$1" response="$2" operation_ids operation_id operation operation_status
  operation_ids="$(jq -r '
    .operations as $operations
    | if ($operations | type) == "array" and
        all($operations[]; .id | type == "string" and test("^[a-zA-Z0-9-]+$"))
      then $operations[].id else error("invalid Neon operations response") end
  ' <<<"$response")"
  while IFS= read -r operation_id; do
    [ -n "$operation_id" ] || continue
    operation_status=""
    for _ in $(seq 1 120); do
      operation="$(neon_get "$api/operations/$operation_id")"
      operation_status="$(jq -er '.operation.status | strings' <<<"$operation")"
      case "$operation_status" in
        finished) break ;;
        scheduling|running|cancelling) ;;
        *)
          printf 'Neon operation %s has unexpected or unsuccessful status %s.\n' \
            "$operation_id" "$operation_status" >&2
          return 1
          ;;
      esac
      sleep 5
    done
    if [ "$operation_status" != finished ]; then
      printf 'Timed out waiting for Neon operation %s.\n' "$operation_id" >&2
      return 1
    fi
  done <<<"$operation_ids"
}

verify_recovery_branch() {
  local branch="$1" id="$2" name="$3" lsn="$4"
  if ! jq -e --arg id "$id" --arg name "$name" --arg parent "$NEON_BRANCH_ID" \
    --arg lsn "$lsn" '
      .branch.id == $id and .branch.name == $name and
      .branch.parent_id == $parent and .branch.parent_lsn == $lsn and
      .branch.default == false and .branch.protected == false
  ' <<<"$branch" >/dev/null; then
    printf 'Neon recovery branch %s does not match the expected unprotected backup for this run.\n' "$id" >&2
    return 1
  fi
}

verify_no_neon_compute() {
  local endpoints
  endpoints="$(neon_get "$1/endpoints")"
  if ! jq -e '.endpoints == []' <<<"$endpoints" >/dev/null; then
    printf 'Could not confirm that Neon recovery branch at %s has no compute endpoints.\n' "$1" >&2
    return 1
  fi
}

case "${1:-}" in
  read-only-inventory)
    for name in HEROKU_API_KEY HEROKU_APP_NAME POSTGREST_APP_NAME \
      MIGRATION_DATABASE_URL APP_DATABASE_IDENTITY_URL HEAD_SHA CORE_IMAGE_DIGEST; do
      require_env "$name"
    done
    core_config="$(heroku config --app "$HEROKU_APP_NAME" --json)"
    postgrest_config="$(heroku config --app "$POSTGREST_APP_NAME" --json)"
    while IFS= read -r secret_value; do
      mask_value "$secret_value"
    done < <(jq -r '[.DATABASE_URL, .JWT_SECRET] | .[] | select(type == "string" and length > 0)' <<<"$core_config")
    while IFS= read -r secret_value; do
      mask_value "$secret_value"
    done < <(jq -r '[.PGRST_DB_URI, .PGRST_JWT_SECRET] | .[] | select(type == "string" and length > 0)' <<<"$postgrest_config")
    export CORE_CONFIG_JSON="$core_config"
    export POSTGREST_CONFIG_JSON="$postgrest_config"
    inventory="$(docker run --rm \
      --env MIGRATION_DATABASE_URL \
      --env APP_DATABASE_IDENTITY_URL \
      --env HEROKU_APP_NAME \
      --env CORE_CONFIG_JSON \
      --env POSTGREST_CONFIG_JSON \
      --env HEAD_SHA \
      --env CORE_IMAGE_DIGEST \
      --env REQUIRE_QUIESCENT_DATABASE \
      --env PLAN_DEMO_DELIVERY \
      --env PLANNED_REVISION \
      "inkcre-production-web:$HEAD_SHA" \
      python -m scripts.automation.production_preflight)"
    if [[ "${PLAN_DEMO_DELIVERY:-}" != true ]]; then
      printf '%s\n' "$inventory"
      exit 0
    fi
    route="$(jq -er '.route | select(. == "regular" or . == "maintenance")' <<<"$inventory")"
    current="$(jq -er '.inventory.current_migration_heads[0]' <<<"$inventory")"
    target="$(jq -er '.inventory.candidate_migration_heads[0]' <<<"$inventory")"
    if [[ "${MANUAL_MAINTENANCE:-}" == true ]]; then route=maintenance; fi
    if [[ "$route" == maintenance && "$GITHUB_RUN_ATTEMPT" != 1 ]]; then
      echo 'Start a fresh maintenance run after inspecting the previous attempt.' >&2
      exit 1
    fi
    if [[ "$route" == maintenance && "${MANUAL_MAINTENANCE:-}" != true ]]; then
      # The old image knows which grants the old schema should have. Missing
      # grants on objects introduced by the new revision are expected here.
      require_env WEB_URL
      readiness_file="$(mktemp)"
      trap 'rm -f "$readiness_file"' EXIT
      if ! curl --fail --silent --show-error --retry 60 --retry-delay 5 \
        --retry-max-time 300 --max-time 30 --output "$readiness_file" "${WEB_URL}readyz" ||
        ! jq -e --arg current "$current" '
          .status == "ready" and .database.status == "ok" and
          .database.migration.current == [$current] and .database.privileges.status == "ok"
        ' "$readiness_file" >/dev/null; then
        echo 'Demo is not healthy on its current revision. Inspect the live contract before maintenance.' >&2
        exit 1
      fi
    fi
    emit_output route "$route"
    emit_output revision "$current"
    printf 'Demo 部署路径 `%s`，当前版本 `%s`，候选版本 `%s`。\n' "$route" "$current" "$target" | append_summary
    ;;
  resume-before-migration)
    # Only automatic maintenance on a previously healthy Eco pair can resume.
    for app_name in "$HEROKU_APP_NAME" "$POSTGREST_APP_NAME"; do
      heroku ps:scale web=1:eco --app "$app_name"
    done
    echo '迁移尚未开始，已恢复原 Demo 的两个 Eco 进程。' | append_summary
    ;;
  stop-services)
    for name in HEROKU_API_KEY HEROKU_APP_NAME POSTGREST_APP_NAME; do
      require_env "$name"
    done
    for app_name in "$HEROKU_APP_NAME" "$POSTGREST_APP_NAME"; do
      app_json="$(heroku apps:info --app "$app_name" --json)"
      jq -e --arg expected "$app_name" '.app.name == $expected' \
        <<<"$app_json" >/dev/null
      heroku ps:scale web=0 --app "$app_name"
      stopped=false
      for _ in $(seq 1 60); do
        dynos="$(heroku ps --app "$app_name" --json)"
        if jq -e 'type == "array" and length == 0' <<<"$dynos" >/dev/null; then
          stopped=true
          break
        fi
        sleep 5
      done
      if [ "$stopped" != true ]; then
        echo "Heroku app $app_name still has dynos after scaling web to zero" >&2
        exit 1
      fi
      printf '%s stopped; no Heroku dynos remain.\n' "$app_name"
    done
    ;;
  backup-branch)
    for name in NEON_API_KEY NEON_BRANCH_ID NEON_PROJECT_ID GITHUB_RUN_ID HEAD_SHA \
      MIGRATION_DATABASE_URL; do
      require_env "$name"
    done

    flush_lsn="$(docker run --rm --env MIGRATION_DATABASE_URL \
      "inkcre-production-web:$HEAD_SHA" \
      python -m scripts.automation.production_preflight flush-lsn)"
    if [[ ! "$flush_lsn" =~ ^[0-9A-Fa-f]+/[0-9A-Fa-f]+$ ]]; then
      echo "PostgreSQL returned an invalid WAL flush LSN" >&2
      exit 1
    fi

    branch_name="core-py-maintenance-$GITHUB_RUN_ID"
    api="https://console.neon.tech/api/v2/projects/$NEON_PROJECT_ID"
    project="$(neon_get "$api")"
    branch_pages="$(list_neon_branches "$api")"
    branches="$(jq -cs 'add' <<<"$branch_pages")"
    branch_count="$(jq -er 'length' <<<"$branches")"
    branch_limit="$(jq -er '.project.owner.branches_limit | numbers' <<<"$project")"
    {
      printf '### Existing Neon maintenance recovery branches\n\n'
      printf 'Neon branch usage: %s of %s.\n\n' "$branch_count" "$branch_limit"
      jq -r --arg parent "$NEON_BRANCH_ID" '
        map(select(.parent_id == $parent and (.name | test("^core-py-maintenance-[0-9]+$"))))
        | if length == 0 then "No existing maintenance recovery branches for this parent."
          else .[] | "- `\(.name)` (`\(.id)`), created `\(.created_at)`, expires `\(.expires_at // "never")`"
          end
      ' <<<"$branches"
      printf '\nReview the originating run and current recovery needs before changing a historical branch.\n'
    } | append_summary
    if [ "$branch_count" -gt "$((branch_limit - 2))" ]; then
      echo "Neon branch quota cannot reserve both the maintenance backup and a preserved recovery branch" >&2
      exit 1
    fi

    matches="$(jq -c --arg name "$branch_name" \
      '[.[] | select(.name == $name)]' <<<"$branches")"
    if [ "$(jq 'length' <<<"$matches")" -ne 0 ]; then
      echo "A Neon branch already uses this maintenance run name; refusing to reuse or overwrite it" >&2
      exit 1
    fi

    request_body="$(jq -cn --arg name "$branch_name" --arg parent "$NEON_BRANCH_ID" \
      --arg lsn "$flush_lsn" '{branch:{name:$name,parent_id:$parent,parent_lsn:$lsn}}')"
    created="$(neon_write POST "$api/branches" "$request_body" 'backup branch')"
    jq -e --arg name "$branch_name" --arg parent "$NEON_BRANCH_ID" \
      --arg lsn "$flush_lsn" \
      '.branch.name == $name and .branch.parent_id == $parent and
       .branch.parent_lsn == $lsn and
       (.branch.id | type == "string" and test("^[a-z0-9-]{1,60}$")) and
       ((.endpoints // []) | length == 0)' <<<"$created" >/dev/null
    backup_branch_id="$(jq -r '.branch.id' <<<"$created")"
    wait_for_neon_operations "$api" "$created"
    branch_url="$api/branches/$backup_branch_id"
    backup_branch="$(neon_get "$branch_url")"
    verify_recovery_branch "$backup_branch" "$backup_branch_id" "$branch_name" "$flush_lsn"
    if ! jq -e '.branch.expires_at == null' <<<"$backup_branch" >/dev/null; then
      echo 'The new Neon recovery branch already has an expiration.' >&2
      exit 1
    fi
    verify_no_neon_compute "$branch_url"
    emit_output backup_branch_id "$backup_branch_id"
    emit_output backup_branch_lsn "$flush_lsn"
    append_summary <<EOF
### Production maintenance recovery branch

- Neon branch: \`$NEON_BRANCH_ID\`
- Backup branch: \`$branch_name\` (\`$backup_branch_id\`)
- Parent LSN: \`$flush_lsn\`
- The backup has no compute endpoint or expiration. Migration is permitted only after this exact branch is confirmed.
- Successful delivery and runtime probes allow a seven-day expiration to be set. If delivery or a probe fails, this run leaves the branch without an expiration for recovery.
EOF
    ;;
  expire-backup-branch)
    for name in NEON_API_KEY NEON_BRANCH_ID NEON_PROJECT_ID GITHUB_RUN_ID \
      BACKUP_BRANCH_ID BACKUP_BRANCH_LSN; do
      require_env "$name"
    done
    if [[ ! "$BACKUP_BRANCH_ID" =~ ^[a-z0-9-]{1,60}$ || \
          ! "$NEON_PROJECT_ID" =~ ^[a-z0-9-]{1,60}$ || \
          ! "$GITHUB_RUN_ID" =~ ^[0-9]+$ || \
          ! "$BACKUP_BRANCH_LSN" =~ ^[0-9A-Fa-f]+/[0-9A-Fa-f]+$ ]]; then
      echo 'Invalid Neon project, recovery branch, maintenance run identifier, or backup LSN.' >&2
      exit 1
    fi

    branch_name="core-py-maintenance-$GITHUB_RUN_ID"
    api="https://console.neon.tech/api/v2/projects/$NEON_PROJECT_ID"
    branch_url="$api/branches/$BACKUP_BRANCH_ID"
    backup_branch="$(neon_get "$branch_url")"
    verify_recovery_branch "$backup_branch" "$BACKUP_BRANCH_ID" "$branch_name" "$BACKUP_BRANCH_LSN"
    verify_no_neon_compute "$branch_url"

    if jq -e '.branch.expires_at == null' <<<"$backup_branch" >/dev/null; then
      expires_at="$(jq -nr 'now + (7 * 86400) | todateiso8601')"
      request_body="$(jq -cn --arg expires_at "$expires_at" '{branch:{expires_at:$expires_at}}')"
      updated="$(neon_write PATCH "$branch_url" "$request_body" 'recovery branch expiration')"
      wait_for_neon_operations "$api" "$updated"

      backup_branch="$(neon_get "$branch_url")"
      verify_recovery_branch "$backup_branch" "$BACKUP_BRANCH_ID" "$branch_name" "$BACKUP_BRANCH_LSN"
      if ! jq -e --arg expected "$expires_at" '.branch.expires_at == $expected' \
        <<<"$backup_branch" >/dev/null; then
        printf 'Neon did not confirm expiration %s for recovery branch %s. Inspect the branch before retrying.\n' \
          "$expires_at" "$BACKUP_BRANCH_ID" >&2
        exit 1
      fi
    else
      if ! expires_at="$(jq -er '.branch.expires_at | select(fromdateiso8601 > now)' \
        <<<"$backup_branch" 2>/dev/null)"; then
        printf 'Could not verify the existing expiration of recovery branch %s. Inspect the branch before retrying.\n' \
          "$BACKUP_BRANCH_ID" >&2
        exit 1
      fi
    fi

    emit_output backup_branch_expires_at "$expires_at"
    append_summary <<EOF
### Neon maintenance recovery branch expiration

- Recovery branch: \`$branch_name\` (\`$BACKUP_BRANCH_ID\`)
- Confirmed expiration: \`$expires_at\`
EOF
    ;;
  *)
    echo "usage: $0 read-only-inventory|resume-before-migration|stop-services|backup-branch|expire-backup-branch" >&2
    exit 2
    ;;
esac
