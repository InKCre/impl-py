修复 `recall` 在统一特征检索的 Core 上返回 404 的问题。需要服务端提供 `POST /retrieval/features`。每种模式仍有独立排名和游标。脚本从 `matches` 改读 `items`，实体标识见 `entity`，检索依据和原始分数见 `reasons`。某种检索失败时命令以 1 退出，保留其他模式的结果。仍仅支持旧路径的部署请沿用此前版本的 CLI。
