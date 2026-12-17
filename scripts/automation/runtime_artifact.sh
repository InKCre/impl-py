#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

build_runtime_image() {
  local target="$1"
  shift
  docker build --provenance=false --build-arg "SOURCE_REVISION=$HEAD_SHA" \
    --target "$target" "$@" .
}

stage_schema_evidence() {
  local contract_directory="${RUNNER_TEMP:-/tmp}/database-contract"
  local expected_manifest="${RUNNER_TEMP:-/tmp}/manifest.json"
  python3 scripts/package_database_schema.py \
    --schema "$contract_directory/database-schema.sql" \
    --roles "$contract_directory/database-roles.sql" \
    --runtime-contract "$contract_directory/runtime-contract.json" \
    --output "$expected_manifest" --source-revision "$HEAD_SHA"
  cmp "$expected_manifest" "$contract_directory/manifest.json"
  install -m 0644 "$contract_directory"/*.sql "$contract_directory"/*.json \
    release/database-contract/
}

case "${1:-}" in
  verify-main-source)
    require_env HEAD_SHA
    test "$(git rev-parse HEAD)" = "$HEAD_SHA"
    git fetch --no-tags origin main
    test "$(git rev-parse origin/main)" = "$HEAD_SHA"
    ;;
  verify-main-history)
    require_env HEAD_SHA
    test "$(git rev-parse HEAD)" = "$HEAD_SHA"
    git fetch --no-tags origin main
    git merge-base --is-ancestor "$HEAD_SHA" origin/main
    ;;
  build-schema-source)
    for name in HEAD_SHA IMAGE_TAG; do require_env "$name"; done
    build_runtime_image runtime --platform linux/amd64 --tag "$IMAGE_TAG"
    ;;
  stage-schema-evidence)
    require_env HEAD_SHA
    stage_schema_evidence
    ;;
  build-local)
    paths="$(python3 -c 'from scripts.dev_database_provider import BUILD_CONTEXT_PATHS; print(*BUILD_CONTEXT_PATHS)')"
    read -r -a source_paths <<< "$paths"
    untracked="$(git ls-files --others --exclude-standard -- "${source_paths[@]}")"
    if [ -n "$untracked" ]; then
      printf 'Stage new Core candidate inputs before building:\n%s\n' "$untracked" >&2
      exit 2
    fi
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    HEAD_SHA="$(git stash create 'InKCre Core candidate')"
    HEAD_SHA="${HEAD_SHA:-$(git rev-parse HEAD)}"
    mkdir "$scratch/source"
    git archive "$HEAD_SHA" | tar -xf - -C "$scratch/source"
    daemon_id="$(docker info --format '{{.ID}}')"
    test -n "$daemon_id"
    printf 'Building Core source %s on Docker daemon %s\n' "$HEAD_SHA" "$daemon_id" >&2
    cd "$scratch/source"
    export RUNNER_TEMP="$scratch" SOURCE_REVISION="$HEAD_SHA"
    export CORE_DATABASE_PASSWORD=candidate-core-database-password-at-least-32-bytes
    export POSTGREST_DATABASE_PASSWORD=candidate-postgrest-password-at-least-32-bytes
    build_runtime_image runtime --load --iidfile "$scratch/runtime.id" >&2
    export IMAGE_TAG="$(cat "$scratch/runtime.id")"
    bash scripts/automation/runtime_contract.sh export >&2
    stage_schema_evidence
    build_runtime_image service --load --iidfile "$scratch/service.id" >&2
    image="$(cat "$scratch/service.id")"
    docker run --rm --pull never "$image" python scripts/container.py db schema --json |
      jq -ce --arg image "$image" --arg daemon "$daemon_id" --arg source "$HEAD_SHA" '
        select(.source_revision == $source)
        | {format: 1, image: $image, daemon_id: $daemon, source_revision,
           contract_revision, schema_digest: .schema.sha256}
      '
    ;;
  publish-immutable)
    require_env GHCR_TOKEN
    require_env HEAD_SHA
    require_env GITHUB_REPOSITORY
    require_env GITHUB_ACTOR
    repository="${GITHUB_REPOSITORY,,}"
    image="ghcr.io/$repository"
    commit_ref="$image:$HEAD_SHA"
    printf '%s' "$GHCR_TOKEN" |
      docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
    needs_push=false
    if ! pull_output="$(docker pull "$commit_ref" 2>&1)"; then
      case "$pull_output" in
        *"manifest unknown"*|*"manifest for $commit_ref not found"*|*" $commit_ref: not found"*)
          build_runtime_image service --platform linux/amd64 --tag "$commit_ref"
          needs_push=true
          ;;
        *)
          printf '%s\n' "$pull_output" >&2
          exit 1
          ;;
      esac
    fi
    test "$(docker inspect --format='{{index .Config.Labels "org.opencontainers.image.revision"}}' "$commit_ref")" = "$HEAD_SHA"
    test "$(docker inspect --format='{{json .Config.Entrypoint}}' "$commit_ref")" = null
    docker inspect --format='{{json .Config.Cmd}}' "$commit_ref" |
      jq -e '. == ["python", "scripts/container.py", "web"]' >/dev/null
    docker run --rm "$commit_ref" python scripts/container.py db schema --json >/dev/null
    test "$(docker inspect --format='{{.Config.User}}' "$commit_ref")" = inkcre
    docker run --rm "$commit_ref" python -c \
      'import pathlib, pip; assert not pathlib.Path("/app/extensions").exists()'
    if [ "$needs_push" = true ]; then
      docker push "$commit_ref"
      docker pull "$commit_ref" >/dev/null
    fi
    digest_ref="$(docker inspect --format='{{index .RepoDigests 0}}' "$commit_ref")"
    test "${digest_ref%%@*}" = "$image"
    emit_output commit_ref "$commit_ref"
    emit_output digest_ref "$digest_ref"
    emit_output image "$image"
    ;;
  promote-main)
    require_env DIGEST_REF
    image="${DIGEST_REF%@*}"
    docker tag "$DIGEST_REF" "$image:main"
    docker push "$image:main"
    docker pull "$image:main" >/dev/null
    docker inspect --format='{{range .RepoDigests}}{{println .}}{{end}}' "$image:main" |
      grep --fixed-strings --line-regexp "$DIGEST_REF"
    ;;
  summarize-runtime)
    for name in HEAD_SHA IMAGE_DIGEST; do require_env "$name"; done
    append_summary <<EOF
### core-py runtime

- Delivery source revision: \`$HEAD_SHA\`
- Immutable image: \`$IMAGE_DIGEST\`
- Contract command: \`python scripts/container.py db contract --json\`
- Schema command: \`python scripts/container.py db schema --json\`
EOF
    ;;
  summarize-production)
    for name in HEAD_SHA EVENT_NAME JOB_STATUS SELECTION_RESULT DELIVERY_RESULT; do
      require_env "$name"
    done
    core_version="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
    if [ "$SELECTION_RESULT" = success ] && [ "${SELECTED:-}" = false ]; then
      result="此候选已被更新的 main 取代。"
    elif [ "${APPLICATION_REQUIRED:-}" = false ]; then
      result="与最近确认上线的提交相比，交付输入没有变化，本次跳过 Heroku 交付。"
    elif [ "$DELIVERY_RESULT" = success ]; then
      result="官方 Demo 部署及探测通过。"
    else
      result="官方 Demo 部署未完成。先运行 Core production read-only preflight 核对当前 main、数据库和已执行的 Heroku 步骤。缺候选镜像时先核对同一提交的 Publish runtime artifact。确认线上状态后由发布负责人运行 impl-py deployment，流程会重新选择当前 main。"
    fi
    append_summary <<EOF
### 官方 Demo 部署结果

$result

| 项目 | 结果 |
| --- | --- |
| 源码声明的 Core 版本 | \`$core_version\` |
| 源码提交 | \`$HEAD_SHA\` |
| 触发方式 | \`$EVENT_NAME\` |
| Job 状态 | \`$JOB_STATUS\` |
| 候选选择 | \`$SELECTION_RESULT\` / selected=\`${SELECTED:-未取得}\` |
| 最近确认上线的 Demo 提交 | \`${DEMO_BASELINE:-未采用}\` |
| 本作业拉取的候选不可变镜像 | \`${IMAGE_DIGEST:-未取得}\` |
| 部署及线上探测 | \`$DELIVERY_RESULT\` |

EOF
    ;;
  summarize-production-preflight)
    require_env HEAD_SHA
    version="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
    append_summary <<EOF
### 生产只读预检失败

- 候选版本：\`$version\`
- 源码提交：\`$HEAD_SHA\`
- 当前 main 核对：\`${SOURCE_RESULT:-未执行}\`
- 候选镜像检查：\`${ARTIFACT_RESULT:-未执行}\`，\`${IMAGE_DIGEST:-未取得}\`
- 数据库与 Peer 清单：\`${INVENTORY_RESULT:-未执行}\`

源提交已过期时，从当前 main 发起 Core production read-only preflight。
镜像缺失时先核对同一提交的 Publish runtime artifact。
环境核对失败时查看对应步骤，修复后重跑只读预检。
EOF
    ;;
  pull-production)
    for name in GHCR_TOKEN HEAD_SHA GITHUB_REPOSITORY GITHUB_ACTOR; do require_env "$name"; done
    image="ghcr.io/${GITHUB_REPOSITORY,,}"
    commit_ref="$image:$HEAD_SHA"
    printf '%s' "$GHCR_TOKEN" |
      docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
    docker pull "$commit_ref"
    test "$(docker inspect --format='{{index .Config.Labels "org.opencontainers.image.revision"}}' "$commit_ref")" = "$HEAD_SHA"
    docker run --rm "$commit_ref" python scripts/container.py db schema --json >/dev/null
    digest_ref="$(docker inspect --format='{{index .RepoDigests 0}}' "$commit_ref")"
    test "${digest_ref%%@*}" = "$image"
    docker tag "$digest_ref" "inkcre-production-web:$HEAD_SHA"
    emit_output digest_ref "$digest_ref"
    ;;
  build-production-transports)
    require_env HEAD_SHA
    docker build --platform linux/amd64 --provenance=false \
      --build-arg "SOURCE_REVISION=$HEAD_SHA" --target heroku-release \
      --tag "inkcre-production-release:$HEAD_SHA" .
    docker build --platform linux/amd64 --provenance=false \
      --build-arg "SOURCE_REVISION=$HEAD_SHA" --file Dockerfile.postgrest \
      --tag "inkcre-production-postgrest:$HEAD_SHA" .
    ;;
  *)
    echo "unknown runtime artifact command: ${1:-}" >&2
    exit 2
    ;;
esac
