批量读取数据库契约，缩短跨区域部署的 `/readyz` 探测耗时，并在每次探测中继续检查契约漂移。
数据库探测默认最多等待 5 秒，可用 `READYZ_TIMEOUT_SECONDS` 调整。超时返回 HTTP 503 及 `probe_timeout` 原因。
