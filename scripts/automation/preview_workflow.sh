#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

validate_preview_identity() {
  require_env PAGES_PROJECT
  require_env PR_NUMBER
  test "$PAGES_PROJECT" = inkcre-core-py-extension-registry-preview
  [[ "$PR_NUMBER" =~ ^[0-9]+$ ]]
}

internal_pull_filter='
  .base.ref == "main" and .head.ref == $branch and .head.repo.full_name == $repo
  and .base.repo.full_name == $repo and .head.sha == $sha
'

validate_closed_pull() {
  for name in GH_TOKEN GITHUB_REPOSITORY PR_NUMBER; do require_env "$name"; done
  [[ "$PR_NUMBER" =~ ^[1-9][0-9]*$ ]]
  gh api "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER" |
    jq -e --arg repo "$GITHUB_REPOSITORY" '
      .state == "closed" and .base.ref == "main" and
      .base.repo.full_name == $repo and .head.repo.full_name == $repo' >/dev/null
}

case "${1:-}" in
  resolve-run)
    if [ -n "${PR_NUMBER:-}" ]; then
      validate_closed_pull
      emit_output operation cleanup
      emit_output pull_number "$PR_NUMBER"
      exit 0
    fi

    for name in GH_TOKEN GITHUB_REPOSITORY RUN_ID RUN_ATTEMPT; do require_env "$name"; done
    [[ "$RUN_ID" =~ ^[1-9][0-9]*$ && "$RUN_ATTEMPT" =~ ^[1-9][0-9]*$ ]]
    run_endpoint="repos/$GITHUB_REPOSITORY/actions/runs/$RUN_ID"
    run="$(gh api "$run_endpoint")"
    if ! jq -e --arg repo "$GITHUB_REPOSITORY" --argjson attempt "$RUN_ATTEMPT" '
      .name == "Preview application build" and .path == ".github/workflows/preview-build.yml" and
      .event == "pull_request" and .conclusion == "success" and .run_attempt == $attempt and
      .repository.full_name == $repo and .head_repository.full_name == $repo' <<<"$run" >/dev/null; then
      echo "Run is no longer an eligible internal preview build."
      exit 0
    fi
    head="$(jq -er '.head_sha | select(test("^[a-f0-9]{40}$"))' <<<"$run")"
    branch="$(jq -er '.head_branch | strings | select(length > 0)' <<<"$run")"
    owner="${GITHUB_REPOSITORY%%/*}"
    pulls="$(gh api --method GET --paginate --slurp "repos/$GITHUB_REPOSITORY/pulls" \
      -f state=all -f base=main -f "head=$owner:$branch" -F per_page=100)"
    # GitHub can omit workflow-run PR associations after close. Resolve the
    # current identity using the authenticated run's repository, branch and SHA.
    pull="$(jq -c --arg repo "$GITHUB_REPOSITORY" --arg branch "$branch" --arg sha "$head" '
      [ .[][] | select('"$internal_pull_filter"') ] |
      ((map(select(.state == "open")) | first) // (max_by(.closed_at))) // empty' <<<"$pulls")"
    if [ -z "$pull" ]; then
      echo "No current internal pull request matches this preview run."
      exit 0
    fi
    pull_number="$(jq -er '.number | select(type == "number" and . > 0)' <<<"$pull")"
    if [ "$(jq -r '.state' <<<"$pull")" = closed ]; then
      emit_output operation cleanup
      emit_output pull_number "$pull_number"
      exit 0
    fi
    artifact="python-preview-$head-$RUN_ATTEMPT"
    artifacts="$(gh api "$run_endpoint/artifacts?name=$artifact")"
    if ! jq -e --arg artifact "$artifact" '
      [.artifacts[] | select(.name == $artifact and .expired == false)] | length == 1
    ' <<<"$artifacts" >/dev/null; then
      echo "The run did not produce an eligible application preview artifact."
      exit 0
    fi
    emit_output operation deploy
    emit_output pull_number "$pull_number"
    emit_output head_sha "$head"
    emit_output artifact_name "$artifact"
    ;;
  verify-closed)
    validate_preview_identity
    validate_closed_pull
    ;;
  application-required)
    for name in GH_TOKEN GITHUB_REPOSITORY PR_NUMBER HEAD_SHA BASE_SHA; do require_env "$name"; done
    [[ "$PR_NUMBER" =~ ^[0-9]+$ ]]
    [[ "$HEAD_SHA" =~ ^[a-f0-9]{40}$ && "$BASE_SHA" =~ ^[a-f0-9]{40}$ ]]
    required=true
    # Only a complete, stable PR diff may suppress delivery; uncertainty keeps the existing path.
    endpoint="repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER"
    if before="$(gh api "$endpoint")" &&
      files="$(gh api --paginate --slurp "$endpoint/files?per_page=100" |
        jq '[.[][] | {filename, previous_filename}]')" &&
      after="$(gh api "$endpoint")" &&
      printf '%s\n' "$before" "$files" "$after" |
        jq -se --arg head "$HEAD_SHA" --arg base "$BASE_SHA" --arg repo "$GITHUB_REPOSITORY" '
          .[0] as $before | .[1] as $files | .[2] as $after |
          all([$before, $after][];
            .state == "open" and .head.sha == $head and .base.sha == $base and
            .head.repo.full_name == $repo and .base.repo.full_name == $repo and
            .base.ref == "main") and
          $before.changed_files > 0 and
          $before.changed_files == $after.changed_files and
          ($files | length) == $before.changed_files and
          all($files[];
            (.filename | startswith("tests/")) and
            ((.previous_filename // .filename) | startswith("tests/")))
        ' >/dev/null; then
      required=false
    fi
    emit_output required "$required"
    if [ "$required" = false ]; then
      printf '%s\n' '### 无需应用 Preview' '' \
        '本次完整 PR 差异仅涉及根 tests/；跳过 wheel、镜像、Registry 和 Heroku 交付。' \
        'Neon 必需检查照常运行；已有现场不删除，PR 关闭清理不受影响。' | append_summary
    else
      printf '%s\n' '### 继续应用 Preview' '' \
        '差异涉及运行产物，或无法确认完整的纯 tests/ 差异；保留既有交付与必需检查。' | append_summary
    fi
    ;;
  build-extensions)
    validate_preview_identity
    preview_inputs="$GITHUB_WORKSPACE/.extension-preview-inputs"
    preview_registry="$GITHUB_WORKSPACE/.extension-preview-registry"
    public_origin="https://pr-$PR_NUMBER.$PAGES_PROJECT.pages.dev"
    pdm run build:extension-preview --output "$preview_inputs"
    pdm run inkcre-ext preview build --inventory "$preview_inputs/extensions.json" \
      --public-origin "$public_origin" --output "$preview_registry"
    ;;
  build-images)
    require_env HEAD_SHA
    require_env SOURCE_DIRECTORY
    docker build --platform linux/amd64 --provenance=false --target heroku-web \
      --build-arg "SOURCE_REVISION=$HEAD_SHA" \
      --tag "inkcre-preview-web:$HEAD_SHA" "$SOURCE_DIRECTORY"
    docker build --platform linux/amd64 --provenance=false --target heroku-release \
      --build-arg "SOURCE_REVISION=$HEAD_SHA" \
      --tag "inkcre-preview-release:$HEAD_SHA" "$SOURCE_DIRECTORY"
    docker build --platform linux/amd64 --provenance=false \
      --file "$SOURCE_DIRECTORY/Dockerfile.postgrest" \
      --build-arg "SOURCE_REVISION=$HEAD_SHA" \
      --tag "inkcre-preview-postgrest:$HEAD_SHA" "$SOURCE_DIRECTORY"
    ;;
  pack-candidate)
    for name in GITHUB_WORKSPACE RUNNER_TEMP HEAD_SHA; do require_env "$name"; done
    bundle="$RUNNER_TEMP/python-preview"
    mkdir -p "$bundle"
    mv "$GITHUB_WORKSPACE/.extension-preview-registry" "$bundle/registry"
    docker image save "inkcre-preview-web:$HEAD_SHA" "inkcre-preview-release:$HEAD_SHA" \
      "inkcre-preview-postgrest:$HEAD_SHA" | gzip -1 > "$bundle/transports.tar.gz"
    ;;
  load-candidate)
    for name in PREVIEW_DIR HEAD_SHA; do require_env "$name"; done
    validate_preview_identity
    test "$(find "$PREVIEW_DIR" ! -type d ! -type f -print -quit)" = ""
    # Pages candidates are static files, never Workers or Functions.
    test "$(find "$PREVIEW_DIR/registry" -name _worker.js -print -quit)" = ""
    test ! -e "$PREVIEW_DIR/registry/functions"
    test -f "$PREVIEW_DIR/registry/simple/index.html"
    docker image load --input "$PREVIEW_DIR/transports.tar.gz"
    docker image inspect "inkcre-preview-web:$HEAD_SHA" "inkcre-preview-release:$HEAD_SHA" \
      "inkcre-preview-postgrest:$HEAD_SHA" >/dev/null
    ;;
  summarize)
    require_env HEAD_SHA
    append_summary <<EOF
### Preview 候选交付结果

| 层 | 本次结果 | 候选身份 |
| --- | --- | --- |
| 源码 | 精确 PR head | \`$HEAD_SHA\` |
| wheel Registry | \`${REGISTRY_RESULT:-未执行}\` | ${REGISTRY_SNAPSHOT:-未取得快照 URL} |
| Core／数据库／PostgREST 交付 | \`${DELIVERY_RESULT:-未执行}\` | 见下方分阶段结果或对应失败步骤 |

Registry 与运行时不是原子交付。Registry 成功而运行时失败时，不能将新的 Registry 当作整个候选已就绪；
旧 Core 或数据库可能仍存在，本流程没有自动回滚。基础探测也不代表 Web 已连接、扩展已启用或业务旅程通过。
EOF
    ;;
  cleanup-apps)
    require_env HEROKU_API_KEY
    require_env PR_NUMBER
    [[ "$PR_NUMBER" =~ ^[0-9]+$ ]]
    apps="$(heroku apps --json)"
    status=0
    for app_name in "inkcre-core-py-pr-$PR_NUMBER" "inkcre-postgrest-pr-$PR_NUMBER"; do
      if jq -e --arg app "$app_name" 'any(.[]; .name == $app)' <<<"$apps" >/dev/null; then
        heroku apps:destroy --app "$app_name" --confirm "$app_name" || status=1
      fi
    done
    exit "$status"
    ;;
  *) echo "usage: $0 resolve-run|verify-closed|application-required|build-extensions|build-images|pack-candidate|load-candidate|summarize|cleanup-apps" >&2; exit 2 ;;
esac
