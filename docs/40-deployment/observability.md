# Python 观测与排障

先确认真实运行环境、时间与执行者，再分别核对业务结果和诊断取得的范围。调试模型、输入和工具时，只在有对应授权的隔离环境打开详细数据；复制日志和证据前脱敏。实际查询后端变化时记录启用时间，不能用当前空窗口证明旧记录不存在。

[跨 Peer 观测](../_shared/20-product-tdd/observability-contract.md)

## 读取较长的记录列表

保留原时间窗和筛选条件，把响应里的 `next_cursor` 原样放进下一次 `query.cursor`，直到没有游标。一次最多返回 500 条。每页可能因体积提前结束。旧版本若只返回 `truncated=true`，请缩小时间窗或升级后重查。切换观测后端时要从头查起。游标只标记位置，读取期间仍可能出现迟到的记录。

PostgreSQL 用时间戳和行 ID 定位。Loki 按[范围查询接口](https://grafana.com/docs/loki/latest/reference/loki-http-api/#query-logs-within-a-range-of-time)的纳秒时间定位，只有同一时刻的记录跨页时才需要额外核对顺序。响应超过 8 MiB 时自动缩小页长。若同一纳秒的记录集合无法在后端和单次读取预算内完整排序，返回失败，请按操作、请求或任务缩小范围。

## 从维护任务定位失败

1. 用 MCP 的 `system_resources` 查询 `collection=jobs`，先按类型定位，再用 ID 读单条。`finished` 只表示处理结束。检查 `state.failed`、`unavailable` 和 `diagnostic_groups`。词法索引、语义索引（含媒体）和媒体解读的分组列出阶段、结果、原因、数量以及已知的上游状态、类别和重试间隔。`retry_seconds` 是处理当时的退避值，实际执行还取决于调度和容量。旧任务没有新字段，不能据此断定没有失败。
2. 先读分组，再查看 `diagnostics` 中的实体。分组统计全部已报告的诊断，样本满时优先保留失败和不同原因。`diagnostics_omitted` 是未展示的样本数。即使将 `diagnostic_limit` 设为零，分组仍在。跳过、暂不可用、无输出与失败分别统计。词法索引另报 `supplementary_failures`，涵盖文件名回退与正文提取失败，可与主结果重叠。一次上游请求可能影响多个目标，不能把目标数当成请求数。
3. 在运维观测查询填 `job_id`，覆盖该任务执行时段。`job.execute` 的 `outcome=partial` 和 `inkcre.job.failed` 标出已完成但有失败计数的任务。用相同的 `inkcre.job.id` 查看嵌套的 `ai.embed` 等操作，核对提供方、模型、调用次数、耗时、`error.type`、`inkcre.failure.category` 和 `inkcre.upstream.status`。这些字段也写入配置的 PostgreSQL 或 Loki 记录后端，无需另启 OTLP。先看后端状态和丢弃计数，再解释缺失的记录。
4. `cloudfront_blocked` 要求同时获得 403、CloudFront 服务器标识和已读响应开头的拒绝标记。它不能说明具体拦截规则。普通 HTTP 错误、超时、DNS、TLS 和连接故障分开记录。联系上游时由获授权的运维人员提取时间和 `inkcre.upstream.request_id`。即使日志已过期，也可查任务原始状态中各组的 `sample_request_id`。只接受已知格式的关联号，缺失时留空。MCP 不公开该编号、异常文本或响应内容。任务号和请求号都不作为指标标签。

新增维护路径时，复用诊断收集器和操作作用域。回归测试要覆盖跳过多于样本上限、零样本、并行任务、开关 OTLP 和通过 MCP 读回脱敏结果。参见 [诊断契约测试](../../tests/test_maintenance_diagnostics.py) 和 [任务集成测试](../../tests/semantic_retrieval/integration/test_semantic_retrieval.py)。

## MCP 请求超时，如何判断慢在哪里

先记录客户端的开始和结束时间、时区、工具名与目标实例。重试是另一次请求，分别核对。不要把账单内容、口令或完整请求体放入排障记录。

1. 确认查询的是提供 Sink 的 Peer。先读观测状态，核对后端、记录开关、丢弃数和最近一次重启。进程重启会重置计数。查询窗口向两端留出余量，等在途请求结束后再查。操作记录在结束时写入，分页要读到没有游标。
2. 分别查询操作 `http.server` 和 `mcp.tool`。前者筛选 `http.route=/sinks/{sink_id}/mcp`，用同一 `inkcre.request.id` 关联工具调用。一次 HTTP 请求未必执行工具，初始化和协议错误也会到达入口。不要按时间相近强行配对。
3. 两层都有记录时比较各自的耗时、结果和 HTTP 状态。HTTP 200 仍可能包含工具错误。只有 HTTP 记录时检查鉴权、协议处理及客户端断开。两层都没有时，先用相邻的已知请求验证查询条件，再对照平台路由、进程生命周期和隧道日志。没有服务端记录只能说明在该观测范围内未找到，不能单凭这一点确定故障在客户端、转发平台或隧道。
4. 对结果未知的写入，先通过业务标识核实是否已落库，再决定要不要重试。例如导入账单时先查所属账簿的文件与期间，提交任务时按类型、时间和状态查已有任务。
