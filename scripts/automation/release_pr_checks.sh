#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

require_env GH_REPO
head="${1:?missing release PR head}"
[[ "$head" =~ ^[0-9a-f]{40}$ ]]
branch=release/next
workflows=(ci.yml branching-database.yml preview-build.yml)

require_open_head() {
  local actual
  actual="$(gh pr list --base main --head "$branch" --state open \
    --json headRefOid,isCrossRepository --jq '.[] | select(.isCrossRepository == false) | .headRefOid')"
  if [[ "$actual" != "$head" ]]; then
    echo "The open internal main <- $branch PR does not point to $head." >&2
    return 1
  fi
}

for attempt in {1..30}; do
  require_open_head
  runs="$(gh api --method GET "repos/$GH_REPO/actions/runs" \
    -f event=pull_request -f branch="$branch" -f head_sha="$head" -F per_page=100 \
    --jq '.workflow_runs')"
  selected=()
  for workflow in "${workflows[@]}"; do
    run="$(jq -c --arg path ".github/workflows/$workflow" --arg head "$head" \
      --arg branch "$branch" --arg repo "$GH_REPO" '
      map(select(.path == $path and .head_sha == $head and .head_branch == $branch
        and .event == "pull_request" and .head_repository.full_name == $repo))
      | max_by(.id) // empty
    ' <<< "$runs")"
    if [[ -z "$run" ]]; then
      continue
    fi
    selected+=("$run")
  done
  if [[ "${#selected[@]}" == "${#workflows[@]}" ]]; then
    break
  fi
  sleep 4
done
if [[ "${#selected[@]}" != "${#workflows[@]}" ]]; then
  echo "Timed out waiting for the three pull_request workflows for $head." >&2
  exit 1
fi
for run in "${selected[@]}"; do
  if jq -e '.status == "action_required" or .conclusion == "action_required"' <<< "$run" >/dev/null; then
    id="$(jq -er '.id | numbers' <<< "$run")"
    require_open_head
    if ! gh api --method POST "repos/$GH_REPO/actions/runs/$id/approve"; then
      echo "GitHub rejected approval for pull_request run $id on $head." >&2
      exit 1
    fi
    echo "Started pull_request run $id for $head."
  fi
done
echo "Found all three pull_request workflows for $head."
