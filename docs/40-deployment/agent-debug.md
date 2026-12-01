# Agent 开发追踪

要复核一次 Agent 运行的输入、工具选择或预算截断，在运行 Agent 的 Peer 上设置 `OBSRV__AGENT_DEBUG=true`，将普通日志级别设为 INFO（`OBSRV__LOGGING_BACKEND_LEVEL=20`）并重启。先执行一次目标操作，核对该 Thread 的事件已经写到预期去处。

App 从共享配置 `inkcre.observability.backend` 选择基础写入和查询后端，未配置时使用 PostgreSQL。当前分支上的 `OBSRV__LOGGING_BACKEND` 旧值不能选择目的地。若使用外部 Loki，普通日志原文默认被替换为固定说明；查看原文涉及该部署的内容与保留政策。基础记录和 Grafana/OTLP 的装配见[可观测性](observability.md)。

## 记录内容

`agent.thread.created` 包含实际模型与工具定义及预算。一次 turn 的模型调用、工具调用、返回、异常和结束各带 Thread ID 与轮次。工具并发完成时，用模型调用序号和 ToolCall ID 对齐。由 Job 发起的运行还能按 `job.<id>` 关联；直接发起的 Agent 也可按 Thread ID 查。事件及序列化规则见[Agent 的运行](../../inkcre_core/business/agent/thread.py)和[调试输出](../../inkcre_core/business/agent/debug.py)。

在内置 PostgreSQL 后端，通过该部署的已认证 PostgREST 可查询：

```text
GET /logs?trace_id=eq.job.42&order=id.asc
GET /logs?attributes->>agent_thread_id=eq.<thread-uuid>&order=id.asc
```

## 使用边界

提示词、输入和 Tool payload 可能包含正文，适用于明确选择的开发或验收环境。二进制只记录省略的字节数。关闭追踪只影响后续运行。看到 started 而缺少 finished 时，同时核对进程终止和日志写入状态；队列可能丢失记录。调试事件不能恢复 Thread，也不能从调用次数推算 token 费用。计量来源和未知用量的表达见[可观测性](observability.md)。
