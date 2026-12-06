#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

for name in GH_TOKEN GITHUB_REPOSITORY GITHUB_RUN_ID GITHUB_SERVER_URL HEAD_SHA; do
  require_env "$name"
done

# Both production writers use the same concurrency group. Walk their
# environment jobs in deployment order, past package publications and no-ops.
previous_demo_source() {
  local history log_url run_id job_id unrelated_run="" workflow step job outcome log_flag=""
  history="$(gh api graphql \
    -f owner="${GITHUB_REPOSITORY%/*}" -f repo="${GITHUB_REPOSITORY#*/}" \
    -f query='
      query($owner: String!, $repo: String!) {
        repository(owner: $owner, name: $repo) {
          deployments(first: 100, environments: ["production"],
            orderBy: {field: CREATED_AT, direction: DESC}) {
            nodes { latestStatus { logUrl } }
          }
        }
      }' \
    --jq '.data.repository.deployments.nodes[] | .latestStatus.logUrl // ""')" || return 1

  while IFS= read -r log_url; do
    [[ "$log_url" =~ ^"$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/"([0-9]+)/job/([0-9]+)$ ]] || return 1
    run_id="${BASH_REMATCH[1]}"
    job_id="${BASH_REMATCH[2]}"
    if [[ "$run_id" == "$GITHUB_RUN_ID" || "$run_id" == "$unrelated_run" ]]; then
      continue
    fi
    workflow="$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run_id" --jq .path)" || return 1
    case "$workflow" in
      .github/workflows/production-deploy.yml)
        step="Deliver production"
        ;;
      .github/workflows/production-maintenance.yml)
        step="Migrate, release, and probe exact production images"
        ;;
      .github/workflows/cli-publish.yml|.github/workflows/extension-publish.yml|\
        .github/workflows/extension-documentation-publish.yml|\
        .github/workflows/production-readonly-preflight.yml)
        unrelated_run="$run_id"
        continue
        ;;
      *)
        return 1
        ;;
    esac

    job="$(gh api "repos/$GITHUB_REPOSITORY/actions/jobs/$job_id")" || return 1
    outcome="$(jq -er --argjson run "$run_id" --arg step "$step" '
      select(.run_id == $run and .conclusion == "success") | .steps[] |
      select(.name == $step) | .conclusion
    ' <<<"$job")" || return 1
    if [[ "$outcome" == skipped && "$step" == "Deliver production" ]]; then
      continue
    fi
    [[ "$outcome" == success ]] || return 1

    # workflow_run.head_sha is the source delivered; the downstream run's
    # own head SHA can instead describe its default-branch workflow context.
    # Recent gh versions block ANSI-colored raw logs by default. Keep the
    # bytes inside the parser and print only the validated source SHA.
    if [[ "$(gh api --help)" == *--allow-escape-sequences* ]]; then
      log_flag=--allow-escape-sequences
    fi
    gh api "repos/$GITHUB_REPOSITORY/actions/jobs/$job_id/logs" ${log_flag:+"$log_flag"} | awk '
      / ##\[start-action display=Probe production peers;id=delivery\./ { probing = 1 }
      / ##\[end-action / { probing = 0 }
      probing && $2 == "HEAD_SHA:" { print $3 }
    '
    return $?
  done <<<"$history"
  return 1
}

if ! baseline="$(previous_demo_source)" ||
   [[ ! "$baseline" =~ ^[0-9a-f]{40}$ ]] ||
   ! git merge-base --is-ancestor "$baseline" "$HEAD_SHA"; then
  echo "No verified preceding Demo delivery on this main history. Continuing with deployment."
  emit_output required true
  exit 0
fi

emit_output baseline "$baseline"
# README.md is copied by the Dockerfile. Only known documentation paths are
# excluded; disabling rename detection checks deletions and additions alike.
if git diff --quiet --no-ext-diff --no-renames "$baseline" "$HEAD_SHA" -- . \
  ':(exclude,top,literal)CONTRIBUTING.md' ':(exclude,top,glob)docs/**/*.md'; then
  echo "No deployment inputs changed since Demo source $baseline."
  emit_output required false
else
  emit_output required true
fi
