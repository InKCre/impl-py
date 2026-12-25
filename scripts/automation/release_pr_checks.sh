#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

require_env GH_REPO
head="${1:?missing release PR head}"
[[ "$head" =~ ^[0-9a-f]{40}$ ]]
branch=release/next

open_pr() {
  gh pr list --base main --head "$branch" --state open \
    --json number,createdAt,headRefOid,isCrossRepository \
    --jq '.[] | select(.isCrossRepository == false)'
}

pr="$(open_pr)"
if ! jq -e --arg head "$head" '.headRefOid == $head and (.number | type == "number") and (.createdAt | type == "string")' <<< "$pr" >/dev/null || [[ -z "$pr" ]]; then
  echo "The open internal main <- $branch PR does not point to $head." >&2
  exit 1
fi

require_same_pr() {
  local current
  current="$(open_pr)"
  if [[ "$current" != "$pr" ]]; then
    echo "The open internal PR changed while waiting for runs on $head." >&2
    return 1
  fi
}

unlinked_runs_allowed() {
  local prs
  # Query across target branches. Two results are enough to rule out uniqueness.
  prs="$(gh pr list --head "$branch" --state open --limit 2 \
    --json number,baseRefName,headRefOid,isCrossRepository)" || return
  jq -c --argjson pr "$pr" 'length == 1 and (.[0]
    | .number == $pr.number and .baseRefName == "main"
      and .headRefOid == $pr.headRefOid and .isCrossRepository == false)' <<< "$prs"
}

confirm_selection() {
  require_same_pr || exit
  if [[ "$needs_unique_pr" == true ]]; then
    local allowed
    allowed="$(unlinked_runs_allowed)" || exit
    [[ "$allowed" == true ]]
  fi
}

discover_run_ids() {
  # Commit check suites can expose runs before the REST runs list indexes them.
  # Only Actions suites have a workflowRun. Do not select app: another organization's
  # IP allow list on an installed app fails the whole query.
  # shellcheck disable=SC2016
  gh api graphql --paginate -f owner="${GH_REPO%/*}" -f repo="${GH_REPO#*/}" -f head="$head" -f query='
    query($owner: String!, $repo: String!, $head: GitObjectID!, $endCursor: String) {
      repository(owner: $owner, name: $repo) {
        object(oid: $head) {
          ... on Commit {
            checkSuites(first: 100, after: $endCursor) {
              nodes { workflowRun { databaseId } }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }
    }
  ' --jq '.data.repository.object.checkSuites.nodes[]?.workflowRun.databaseId | numbers'
}

approved=" "
selected='[]'
total_deadline=$((SECONDS + 1800))
idle_deadline=$((SECONDS + 600))
while (( SECONDS < idle_deadline && SECONDS < total_deadline )); do
  require_same_pr
  ids="$(discover_run_ids)"
  runs="$(
    for id in $ids; do
      gh api "repos/$GH_REPO/actions/runs/$id" || exit
    done
  )"
  allow_unlinked="$(unlinked_runs_allowed)"
  current="$(jq -sc --argjson pr "$pr" --arg branch "$branch" --arg repo "$GH_REPO" \
    --argjson allow_unlinked "$allow_unlinked" '
    ["ci.yml", "branching-database.yml", "preview-build.yml"] as $workflows
    | map(select(.head_sha == $pr.headRefOid and .head_branch == $branch
        and .event == "pull_request" and .head_repository.full_name == $repo
        and (.pull_requests | type == "array")
        and (if (.pull_requests | length) > 0 then any(.pull_requests[]; .number == $pr.number)
             else $allow_unlinked and .created_at >= $pr.createdAt end))) as $runs
    | [$workflows[] as $file | {file: $file} + ($runs
       | map(select(.path == (".github/workflows/" + $file))) | max_by(.id)
       | {id, status, conclusion,
          unlinked: (.pull_requests == []),
          waiting: (.status == "action_required" or .conclusion == "action_required"),
          started: (.status == "queued" or .status == "in_progress" or .status == "completed")})]
  ' <<< "$runs")"
  if [[ "$current" != "$selected" ]]; then
    selected="$current"
    idle_deadline=$((SECONDS + 600))
  fi
  if jq -e 'all(.[]; .id != null)' <<< "$selected" >/dev/null; then
    needs_unique_pr="$(jq -c 'any(.[]; .unlinked)' <<< "$selected")"
    if jq -e 'all(.[]; .started and (.waiting | not))' <<< "$selected" >/dev/null; then
      if confirm_selection; then
        (( SECONDS < total_deadline )) || break
        echo "All three pull_request workflows left approval for $head."
        exit 0
      fi
    fi
    waiting_ids="$(jq -r '.[] | select(.waiting) | .id | numbers' <<< "$selected")" || {
      jq_status=$?
      echo "Failed to read waiting pull_request run IDs for $head (jq exit $jq_status)." >&2
      exit "$jq_status"
    }
    for id in $waiting_ids; do
      if [[ "$approved" == *" $id "* ]]; then
        continue
      fi
      confirm_selection || break
      (( SECONDS < total_deadline )) || break
      if ! gh api --method POST "repos/$GH_REPO/actions/runs/$id/approve"; then
        echo "GitHub rejected approval for pull_request run $id on $head." >&2
        exit 1
      fi
      approved+="${id} "
      idle_deadline=$((SECONDS + 600))
    done
  fi
  (( SECONDS < total_deadline )) || break
  sleep 4
done
limit="10-minute inactivity limit"
if (( SECONDS >= total_deadline )); then
  limit="30-minute total limit"
fi
echo "Timed out waiting for all three pull_request workflows to leave approval for $head ($limit)." >&2
jq -r '.[] | "\(.file): " + (if .id == null then "not found"
  else "run \(.id), status=\(.status), conclusion=\(.conclusion // "none")" end)' <<< "$selected" >&2
exit 1
