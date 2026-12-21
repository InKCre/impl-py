Python SDK、普通 HTTP 和 Agent 图工具统一使用 `from_block_id`、`to_block_id`。创建关系和提交图仍接受 `from_`、`to_`，已发布扩展仍可读写旧属性或用旧关键字创建、更新关系。Peer 语义检索 v1 保留原字段名。请先升级到 Python Host SDK 0.3.20，再更新使用新字段的扩展。
