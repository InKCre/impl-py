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

approved=" "
for attempt in {1..30}; do
  require_same_pr
  runs="$(gh api --method GET "repos/$GH_REPO/actions/runs" \
    -f event=pull_request -f branch="$branch" -f head_sha="$head" -F per_page=100 \
    --jq '.workflow_runs')"
  # GitHub can omit PR links for bot-created runs. Only use that fallback for
  # this repository's reserved branch and runs created during this PR's lifetime.
  selected="$(jq -c --argjson pr "$pr" --arg branch "$branch" --arg repo "$GH_REPO" '
    ["ci.yml", "branching-database.yml", "preview-build.yml"] as $workflows
    | map(select(.head_sha == $pr.headRefOid and .head_branch == $branch
        and .event == "pull_request" and .head_repository.full_name == $repo
        and (.pull_requests | type == "array")
        and (if (.pull_requests | length) > 0 then any(.pull_requests[]; .number == $pr.number)
             else .created_at >= $pr.createdAt end))) as $runs
    | [$workflows[] as $file | ($runs | map(select(.path == (".github/workflows/" + $file)))
       | max_by(.id) | select(. != null))]
    | map({id, waiting: (.status == "action_required" or .conclusion == "action_required"),
          started: (.status == "queued" or .status == "in_progress" or .status == "completed")})
  ' <<< "$runs")"
  if [[ "$(jq length <<< "$selected")" == 3 ]]; then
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
    done
  fi
  sleep 4
done
echo "Timed out waiting for all three pull_request workflows to leave approval for $head." >&2
exit 1
