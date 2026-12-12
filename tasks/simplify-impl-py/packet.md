# 简化 Python 实现

2026-12-12，基于 `dad4660`，在本地分支 `feat/simplify-impl-py` 验证。按用户确认，保留功能、接口、历史迁移和独立发行边界，局部争取缩至 1/2 到 1/4，报告全仓实际降幅。未合并或部署。

## 结果

| 范围 | Python 行数 | 控制分支 |
| --- | ---: | ---: |
| 全仓 517 个运行时文件 | 50,353 → 48,447 | 3,789 → 3,561 |
| 其中 127 个兼容导入入口 | 1,289 → 654 | 127 → 0 |
| 其余 390 个文件 | 49,064 → 47,793 | 3,662 → 3,561 |
| 双向寻路，含方向表、搜索状态及路径还原 | 245 → 107 | 34 → 16 |
| 整理业务整个目录 | 2,635 → 2,065 | 132 → 113 |
| Twitter 归档和持久模型合计 | 827 → 510 | 8 → 4 |

按 Git 跟踪的 Python 文件统计物理行，排除测试、脚本、迁移和任务记录。分支按 AST 的 if、条件表达式、循环、except、match 分支和推导式筛选条件计数。旧入口的 127 个分支全部是 TYPE_CHECKING。显式 Any 引用从 410 降至 342，AI 业务目录从 9 降至 0。

保留七个独立整理任务和每种行为的判断规则，共用选取候选与执行流程。检索保留分路排名与局部错误，MCP 证据按 mode 区分，AI 消息和内容按 type 分派。CLI 的三种创建命令共享请求构造。扩展安装仍由运行时负责，数据库权限与字段白名单不变。

参考 [Python AI 代码反模式](https://github.com/FairPlay-AI/detect-antipatterns) 和 [Ruff 规则](https://docs.astral.sh/ruff/rules/)。默认启用 RET505、RET507、SIM103、SIM114、TRY203。用 `pdm run ruff check --select PLR0912,ANN401 --statistics app inkcre_core extensions run.py` 复查，分支过多的函数从 20 降至 14，显式 Any 签名告警从 76 降至 49。两项作为审查依据，未屏蔽存量告警。

## 验证

- 主仓检查通过，含 266 项离线测试、类型检查、数据库边界与 SDK wheel 独立导入。11 个扩展 wheel 校验通过。
- 独占 PostgreSQL 17 与 pgvector 上 135 项通过，覆盖真实 HTTP MCP 和路径边界。5 项离线测试与 1 项 Linux TCP_INFO 测试跳过。
- 新旧实现对照 7,200 个图查询结果，六份 Twitter JSON Schema 一致。127 个旧路径按两种导入顺序均返回原 SDK 模块。
- CLI 格式、lint、类型及 4 项测试通过。隐藏工作树被 CLI 版 Pyrefly 默认排除，显式指定 src 复查。另用模拟 HTTP 检查 Job、Source、Sink 的创建与 Schema 查询。
- 七条整理任务用真实候选数据执行到 Agent 调用边界。两种 AI 接口用真实 SDK 配合模拟 HTTP 检查多模态内容、工具调用和流式分片。未调用外部模型或在线归档服务。
