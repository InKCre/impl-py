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

discover_run_ids() {
  # Commit check suites can expose runs before the REST runs list indexes them.
  # shellcheck disable=SC2016
  gh api graphql --paginate -f owner="${GH_REPO%/*}" -f repo="${GH_REPO#*/}" -f head="$head" -f query='
    query($owner: String!, $repo: String!, $head: GitObjectID!, $endCursor: String) {
      repository(owner: $owner, name: $repo) {
        object(oid: $head) {
          ... on Commit {
            checkSuites(first: 100, after: $endCursor) {
              nodes { app { slug } workflowRun { databaseId } }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }
    }
  ' --jq '.data.repository.object.checkSuites.nodes[]? | select(.app.slug == "github-actions") | .workflowRun.databaseId | numbers'
}

approved=" "
selected=""
deadline=$((SECONDS + 600))
while (( SECONDS < deadline )); do
  require_same_pr
  ids="$(discover_run_ids)"
  runs="$(
    for id in $ids; do
      gh api "repos/$GH_REPO/actions/runs/$id" || exit
    done
  )"
  # GitHub can omit PR links for bot-created runs. Only use that fallback for
  # this repository's reserved branch and runs created during this PR's lifetime.
  current="$(jq -sc --argjson pr "$pr" --arg branch "$branch" --arg repo "$GH_REPO" '
    ["ci.yml", "branching-database.yml", "preview-build.yml"] as $workflows
    | map(select(.head_sha == $pr.headRefOid and .head_branch == $branch
        and .event == "pull_request" and .head_repository.full_name == $repo
        and (.pull_requests | type == "array")
        and (if (.pull_requests | length) > 0 then any(.pull_requests[]; .number == $pr.number)
             else .created_at >= $pr.createdAt end))) as $runs
    | [$workflows[] as $file | {file: $file} + ($runs
       | map(select(.path == (".github/workflows/" + $file))) | max_by(.id)
       | {id, status, conclusion,
          waiting: (.status == "action_required" or .conclusion == "action_required"),
          started: (.status == "queued" or .status == "in_progress" or .status == "completed")})]
  ' <<< "$runs")"
  if [[ "$current" != "$selected" ]]; then
    selected="$current"
    deadline=$((SECONDS + 600))
  fi
  if jq -e 'all(.[]; .id != null)' <<< "$selected" >/dev/null; then
    if jq -e 'all(.[]; .started and (.waiting | not))' <<< "$selected" >/dev/null; then
      require_same_pr
      echo "All three pull_request workflows left approval for $head."
      exit 0
    fi
    for id in $(jq -r '.[] | select(.waiting) | .id | numbers' <<< "$selected"); do
      if [[ "$approved" == *" $id "* ]]; then
        continue
      fi
      require_same_pr
      if ! gh api --method POST "repos/$GH_REPO/actions/runs/$id/approve"; then
        echo "GitHub rejected approval for pull_request run $id on $head." >&2
        exit 1
      fi
      approved+="${id} "
      deadline=$((SECONDS + 600))
    done
  fi
  sleep 4
done
echo "Timed out waiting for all three pull_request workflows to leave approval for $head." >&2
jq -r '.[] | "\(.file): " + (if .id == null then "not found"
  else "run \(.id), status=\(.status), conclusion=\(.conclusion // "none")" end)' <<< "$selected" >&2
exit 1
