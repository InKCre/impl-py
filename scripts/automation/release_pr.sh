#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

require_env GH_TOKEN
branch=release/next
root_sha="$(git rev-parse HEAD)"
projects=()
read -r -a projects <<< "${PROJECTS:-}"

prepared="$(pdm run release:prepare --json "${projects[@]}")"
if [ "$(jq length <<< "$prepared")" = 0 ]; then
  echo "No pending release fragments for the selected projects."
  exit 0
fi

git fetch --no-tags origin main
if [ "$(git rev-parse origin/main)" != "$root_sha" ]; then
  echo "Protected main advanced. Run Prepare Version PR again from main." >&2
  exit 1
fi

title="chore(release): $(jq -r 'if length == 1 then (.[0] | .project + " " + .version) else "Version PR（" + (length | tostring) + " 个项目）" end' <<< "$prepared")"
body="$(mktemp)"
trap 'rm -f -- "$body"' EXIT
{
  printf '准备从受保护主线 `%s` 发行以下版本。\n\n' "$root_sha"
  jq -r '.[] | "- `\(.project)` \(.previous) → **\(.version)**，见 `\(.changelog)`。"' <<< "$prepared"
  if jq -e 'any(.[]; .project == "core")' <<< "$prepared" >/dev/null; then
    printf '\nCore 合并后发布同一源码的版本镜像，并更新 `%s` 发现渠道。\n' \
      "$(bash scripts/automation/core_release.sh channel)"
  fi
} > "$body"

remote_ref="refs/remotes/origin/$branch"
expected_sha="$(git rev-parse --verify --quiet "$remote_ref" || true)"
git config user.name github-actions[bot]
git config user.email 41898282+github-actions[bot]@users.noreply.github.com
git add --all
git commit -m "$title"
pr_head="$(git rev-parse HEAD)"
if [ -z "$expected_sha" ] ||
  [ "$(git rev-parse "$expected_sha^")" != "$root_sha" ] ||
  ! git diff --quiet "$expected_sha" HEAD; then
  git push --force-with-lease="refs/heads/$branch:$expected_sha" origin "HEAD:refs/heads/$branch"
else
  pr_head="$expected_sha"
fi

pr_number="$(gh pr list --base main --head "$branch" --state open --json number --jq '.[0].number // empty')"
if [ -n "$pr_number" ]; then
  gh pr edit "$pr_number" --title "$title" --body-file "$body"
else
  gh pr create --base main --head "$branch" --title "$title" --body-file "$body"
fi

# Resolve the open PR again after creation and use the head actually pushed.
bash scripts/automation/release_pr_checks.sh "$pr_head"
