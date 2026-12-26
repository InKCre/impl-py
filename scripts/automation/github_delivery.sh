#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

require_env GH_TOKEN
require_env GITHUB_REPOSITORY
require_env HEAD_SHA

if [[ ! "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "HEAD_SHA must be a lowercase 40-character Git SHA" >&2
  exit 1
fi

preview_selection() {
  local pull mode
  pull="$(gh api "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER")" || return
  mode="$(preview_mode <<<"$pull")" || return
  jq -er --arg mode "$mode" --arg requested "$PREVIEW_MODE" --arg repo "$GITHUB_REPOSITORY" --arg sha "$HEAD_SHA" '
    if .base.repo.full_name != $repo or .head.repo.full_name != $repo or .base.ref != "main"
      then error("Unexpected preview PR repository or target branch")
    elif (.head.sha | type) != "string" or (.head.sha | test("^[a-f0-9]{40}$") | not)
      then error("Invalid preview PR head")
    elif .state != "open" and .state != "closed"
      then error("Unexpected preview PR state")
    else (.state == "open" and .head.sha == $sha and $mode != "none" and $mode == $requested) | tostring
    end
  ' <<<"$pull"
}

case "${1:-}" in
  select-current-main)
    main_sha="$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq '.object.sha')"
    if [ "$main_sha" = "$HEAD_SHA" ]; then
      emit_output selected true
    else
      echo "Main advanced to $main_sha. Skipping older candidate $HEAD_SHA."
      emit_output selected false
    fi
    exit 0
    ;;
  preview|preview-current)
    require_env PR_NUMBER
    require_env PREVIEW_MODE
    case "$PR_NUMBER" in
      ''|*[!0-9]*) echo "Invalid pull request number" >&2; exit 1 ;;
    esac
    if [ "$1" = preview-current ]; then
      selected="$(preview_selection)"
      if [ "$selected" = false ]; then
        echo "Preview candidate is no longer requested or current."
      fi
      emit_output selected "$selected"
      exit 0
    fi
    required_checks=(
      "impl-py checks"
      "impl-py e2e tests"
      "Provision isolated branch"
    )
    ;;
  *)
    echo "usage: $0 select-current-main|preview|preview-current" >&2
    exit 2
    ;;
esac

for _ in $(seq 1 120); do
  selected="$(preview_selection)"
  if [ "$selected" = false ]; then
    echo "Preview candidate is no longer requested or current."
    emit_output selected false
    exit 0
  fi
  checks_json="$(
    gh api \
      -H "Accept: application/vnd.github+json" \
      "repos/$GITHUB_REPOSITORY/commits/$HEAD_SHA/check-runs?per_page=100"
  )"
  waiting=false
  blocked_checks=""
  for check_name in "${required_checks[@]}"; do
    check="$(
      jq -r --arg name "$check_name" \
        '[.check_runs[] |
          select(.name == $name and .app.slug == "github-actions")] |
          max_by(.id) |
          [(if .status == "completed" then .conclusion else null end) // "pending",
            .html_url // ""] | @tsv' \
        <<<"$checks_json"
    )"
    IFS=$'\t' read -r conclusion check_url <<<"$check"
    case "$conclusion" in
      success) ;;
      pending) waiting=true ;;
      *)
        printf -v blocked_check -- '- [%s](%s) · `%s`\n' "$check_name" "$check_url" "$conclusion"
        blocked_checks+="$blocked_check"
        ;;
    esac
  done
  if [ -n "$blocked_checks" ]; then
    printf '### 应用预览已跳过\n\n提交 `%s` 的下列必需检查未通过。\n\n%s\n%s\n' \
      "$HEAD_SHA" "$blocked_checks" \
      '同一提交的必需检查通过后，在此运行中选择 **Re-run all jobs**。若预览制品已过期，重跑 **Preview application build** 的全部作业。' |
      append_summary
    emit_output selected false
    exit 0
  fi
  if [ "$waiting" = false ]; then
    emit_output selected true
    exit 0
  fi
  sleep 5
done

echo "Timed out waiting for required checks for $HEAD_SHA" >&2
exit 1
