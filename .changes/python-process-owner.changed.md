Python 服务统一由 run.py 启动和执行进程重启。HTTP 请求 DEBUG 日志省略查询参数。Core 统一排空可观测性队列并关闭导出器，移除已停用的 Logtail 写入器及旧 PostgreSQL 日志队列。
