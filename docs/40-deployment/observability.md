# Python 观测与排障

先确认真实运行环境、时间与执行者，再分别核对业务结果和诊断取得的范围。调试模型、输入和工具时，只在有对应授权的隔离环境打开详细数据；复制日志和证据前脱敏。实际查询后端变化时记录启用时间，不能用当前空窗口证明旧记录不存在。

[跨 Peer 观测](../_shared/20-product-tdd/observability-contract.md)

## 读取较长的记录列表

保留原时间窗和筛选条件，把响应里的 `next_cursor` 原样放进下一次 `query.cursor`，直到没有游标。一次最多返回 500 条。每页可能因体积提前结束。旧版本若只返回 `truncated=true`，请缩小时间窗或升级后重查。切换观测后端时要从头查起。游标只标记位置，读取期间仍可能出现迟到的记录。

PostgreSQL 用时间戳和行 ID 定位。Loki 按[范围查询接口](https://grafana.com/docs/loki/latest/reference/loki-http-api/#query-logs-within-a-range-of-time)的纳秒时间定位，只有同一时刻的记录跨页时才需要额外核对顺序。响应超过 8 MiB 时自动缩小页长。若同一纳秒的记录集合无法在后端和单次读取预算内完整排序，返回失败，请按操作、请求或任务缩小范围。
