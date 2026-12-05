#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

channel=stable

select_release() {
  for name in GH_TOKEN GITHUB_REPOSITORY EVENT_NAME HEAD_SHA; do require_env "$name"; done
  if [[ ! "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Core release needs an exact 40-character source SHA." >&2
    return 1
  fi
  git fetch --no-tags origin main
  if ! git merge-base --is-ancestor "$HEAD_SHA" origin/main; then
    echo "Core release source $HEAD_SHA is outside protected main." >&2
    return 1
  fi

  local version=''
  if git cat-file -e "$HEAD_SHA:.github/workflows/core-release.yml"; then
    local prs pr base
    prs="$(gh api "repos/$GITHUB_REPOSITORY/commits/$HEAD_SHA/pulls")"
    pr="$(jq -ce --arg sha "$HEAD_SHA" --arg repo "$GITHUB_REPOSITORY" '
      [ .[] | select(
        .merged_at and .merge_commit_sha == $sha and
        .base.ref == "main" and .base.repo.full_name == $repo and
        .head.repo.full_name == $repo and
        (.head.ref == "release/next" or (.head.ref | startswith("release/project/")))
      ) ]
      | if length > 1 then error("Ambiguous Version PR for Core release") else .[0] // {} end
    ' <<< "$prs")"
    base="$(jq -r '.base.sha // empty' <<< "$pr")"
    if [ -n "$base" ]; then
      [[ "$base" =~ ^[0-9a-f]{40}$ ]]
      git merge-base --is-ancestor "$base" "$HEAD_SHA"
      version="$(python3 scripts/release.py core-release-version --base "$base" --source "$HEAD_SHA")"
    fi
  fi
  if [ -z "$version" ]; then
    echo "Source $HEAD_SHA did not merge a new Core version."
    if [ "$EVENT_NAME" = workflow_dispatch ]; then return 1; fi
    return 0
  fi

  emit_output source_sha "$HEAD_SHA"
  emit_output version "$version"
  append_summary <<EOF_SUMMARY
### Core \`$version\` release
- Version PR: #$(jq -r '.number' <<< "$pr")
- Source: \`$HEAD_SHA\`
- Discovery channel: \`$channel\`
EOF_SUMMARY
}

registry_digest() {
  local ref="$1" result
  if result="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$ref" 2>&1)"; then
    if [[ ! "$result" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "Unexpected registry descriptor for $ref: $result" >&2
      return 1
    fi
    printf '%s\n' "$result"
  elif [ "$result" != "ERROR: $ref: not found" ]; then
    printf '%s\n' "$result" >&2
    return 1
  fi
}

copy_digest() {
  local source="$1" target="$2"
  docker buildx imagetools create --prefer-index=false --tag "$target" "$source"
  if [ "$(registry_digest "$target")" != "${source##*@}" ]; then
    echo "Registry descriptor for $target does not match $source." >&2
    return 1
  fi
}

publish_version() {
  for name in HEAD_SHA CORE_VERSION GITHUB_REPOSITORY GITHUB_ACTOR GHCR_TOKEN; do require_env "$name"; done
  local image="ghcr.io/${GITHUB_REPOSITORY,,}"
  local source_tag="$image:$HEAD_SHA" version_tag="$image:$CORE_VERSION"
  local digest existing source_ref schema installed_version
  printf '%s' "$GHCR_TOKEN" | docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin

  digest="$(registry_digest "$source_tag")"
  if [ -z "$digest" ]; then
    echo "Publish runtime artifact for $HEAD_SHA before retrying Core release." >&2
    return 1
  fi
  source_ref="$image@$digest"
  existing="$(registry_digest "$version_tag")"
  if [ -n "$existing" ] && [ "$existing" != "$digest" ]; then
    echo "Version $version_tag already points to $existing. Refusing to overwrite it with $digest." >&2
    return 1
  fi

  docker pull "$source_ref"
  test "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$source_ref")" = "$HEAD_SHA"
  schema="$(docker run --rm --pull never "$source_ref" python scripts/container.py db schema --json |
    jq -er --arg source "$HEAD_SHA" 'select(.source_revision == $source) | .schema.sha256')"
  installed_version="$(docker run --rm --pull never "$source_ref" python -c 'from importlib.metadata import version; print(version("inkcre-core"))')"
  test "$installed_version" = "$CORE_VERSION"

  if [ -z "$existing" ]; then
    copy_digest "$source_ref" "$version_tag"
  fi
  emit_output digest_ref "$source_ref"
  append_summary <<EOF_SUMMARY
### Published Core version
- Version image: \`$version_tag\`
- Exact registry descriptor: \`$source_ref\`
- Source: \`$HEAD_SHA\`
- Embedded schema SHA-256: \`$schema\`
EOF_SUMMARY
}

publish_channel() {
  for name in HEAD_SHA DIGEST_REF GITHUB_REPOSITORY; do require_env "$name"; done
  local image="ghcr.io/${GITHUB_REPOSITORY,,}"
  local channel_tag="$image:$channel"
  local previous previous_sha
  previous="$(registry_digest "$channel_tag")"
  if [ "$previous" != "${DIGEST_REF##*@}" ]; then
    if [ -n "$previous" ]; then
      previous_sha="$(docker buildx imagetools inspect --format '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}' "$image@$previous")"
      [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]]
      git fetch --no-tags origin main
      git merge-base --is-ancestor "$previous_sha" origin/main
      if [ "$previous_sha" != "$HEAD_SHA" ] &&
        git merge-base --is-ancestor "$HEAD_SHA" "$previous_sha"; then
        append_summary <<EOF_SUMMARY
### Core discovery channel kept its newer release
- Current channel: \`$channel_tag\` at \`$image@$previous\`
- Current source: \`$previous_sha\`
EOF_SUMMARY
        return
      fi
      git merge-base --is-ancestor "$previous_sha" "$HEAD_SHA"
      python3 scripts/release.py core-release-version --base "$previous_sha" --source "$HEAD_SHA" >/dev/null
    fi
    copy_digest "$DIGEST_REF" "$channel_tag"
  fi
  append_summary <<EOF_SUMMARY
### Core discovery channel
- Channel: \`$channel_tag\`
- Exact registry descriptor: \`$DIGEST_REF\`
EOF_SUMMARY
}

case "${1:-}" in
  channel) printf '%s\n' "$channel" ;;
  select) select_release ;;
  publish-version) publish_version ;;
  publish-channel) publish_channel ;;
  *) echo "usage: $0 channel|select|publish-version|publish-channel" >&2; exit 2 ;;
esac
