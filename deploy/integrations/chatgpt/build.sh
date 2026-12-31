#!/usr/bin/env bash
set -euo pipefail
base="${1:?usage: build.sh CORE_IMAGE OUTPUT_IMAGE [CONTEXT]}"
output="${2:?usage: build.sh CORE_IMAGE OUTPUT_IMAGE [CONTEXT]}"
context="${3:-$(dirname "$0")}"
if [ "$base" = "$output" ]; then
  echo 'Python App input and composition output must have distinct tags' >&2
  exit 2
fi
docker build --platform linux/amd64 --provenance=false \
  --build-arg "CORE_IMAGE=$base" --label "io.inkcre.chatgpt.core-image=$base" \
  --tag "$output" "$context"
