跨区域部署的 `/readyz` 复用专用连接，通过一轮数据库往返完整检查契约漂移。
数据库探测默认最多等待 5 秒，可用 `READYZ_TIMEOUT_SECONDS` 调整。超时返回 HTTP 503 及 `probe_timeout` 原因。
