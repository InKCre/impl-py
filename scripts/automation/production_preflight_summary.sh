#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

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
